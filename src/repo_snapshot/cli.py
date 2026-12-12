"""Typer CLI over the typed core operations.

Heavy imports (pydantic, structlog, the MCP SDK) happen inside commands so that
``repo-snapshot --help`` and ``--version`` stay fast and never import ``mcp``.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import sys
from collections.abc import Iterator
from pathlib import Path
from textwrap import fill
from typing import TYPE_CHECKING, Annotated, Any

import typer

from . import __version__

if TYPE_CHECKING:  # pragma: no cover
    from . import distribute
    from ._foundation import LogSession
    from .config import SnapshotConfig
    from .runner import RunSummary

app = typer.Typer(
    name="repo-snapshot",
    help="Export local Git repositories to timestamped cloud-drive snapshots.",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode=None,
    pretty_exceptions_enable=False,
)
config_app = typer.Typer(help="Inspect configuration.", no_args_is_help=True, rich_markup_mode=None)
logs_app = typer.Typer(
    help="Locate and prune log files.", no_args_is_help=True, rich_markup_mode=None
)
mcp_app = typer.Typer(
    help="MCP server and direct tool calls.", no_args_is_help=True, rich_markup_mode=None
)
plugin_app = typer.Typer(
    help="Generate client plugin files.", no_args_is_help=True, rich_markup_mode=None
)
distribute_app = typer.Typer(
    help="Plan, run, inspect and merge snapshot shards.",
    no_args_is_help=True,
    rich_markup_mode=None,
)
app.add_typer(config_app, name="config")
app.add_typer(logs_app, name="logs")
app.add_typer(mcp_app, name="mcp")
app.add_typer(plugin_app, name="plugin")
app.add_typer(distribute_app, name="distribute")

ConfigOpt = Annotated[
    Path | None, typer.Option("--config", "-c", help="Config file (or REPO_SNAPSHOT_CONFIG).")
]
SetOpt = Annotated[
    list[str] | None, typer.Option("--set", "-s", help="Override a key: dotted.path=value.")
]
JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable JSON on stdout.")]
VerboseOpt = Annotated[int, typer.Option("--verbose", "-v", count=True, help="More console logs.")]
QuietOpt = Annotated[bool, typer.Option("--quiet", "-q", help="Console warnings only.")]
DryRunOpt = Annotated[
    bool, typer.Option("--dry-run", "-n", help="Plan only; write nothing locally or remotely.")
]
ReposOpt = Annotated[
    str | None, typer.Option("--repos", help="Restrict work to these comma-separated repo names.")
]
TierOpt = Annotated[
    int | None, typer.Option("--tier", min=1, help="Select one priority tier (starting at 1).")
]
RepoJobsOpt = Annotated[
    int | None, typer.Option("--repo-parallelism", min=1, help="Maximum concurrent repositories.")
]
BatchJobsOpt = Annotated[
    int | None,
    typer.Option("--batch-parallelism", min=1, help="Maximum concurrent upload batches."),
]


def _job_overrides(
    set_: list[str] | None, repo_jobs: int | None, batch_jobs: int | None = None
) -> list[str]:
    values = {"execution.repo_parallelism": repo_jobs, "remote.batch_parallelism": batch_jobs}
    return [
        *(set_ or []),
        *(f"{key}={value}" for key, value in values.items() if value is not None),
    ]


def _version_cb(value: bool) -> None:
    if value:
        typer.echo(f"repo-snapshot {__version__}")
        raise typer.Exit(0)


@app.callback()
def _root(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_cb, is_eager=True, help="Print the version and exit."
        ),
    ] = False,
) -> None:
    """Export local Git repositories to timestamped cloud-drive snapshots."""


def _split(repos: str | None) -> list[str] | None:
    if repos is None:
        return None
    names = [r.strip() for r in repos.split(",") if r.strip()]
    if not names:
        raise typer.BadParameter("provide at least one repository name", param_hint="--repos")
    return names


@contextlib.contextmanager
def _session(
    command: str,
    config: Path | None,
    set_: list[str] | None,
    verbose: int,
    quiet: bool,
    json_out: bool,
    *,
    force_stderr: bool = False,
) -> Iterator[tuple[SnapshotConfig, LogSession]]:
    from ._foundation import start_logging
    from .config import load_config

    cfg = load_config(config, overrides=set_ or [])
    preset = "quiet" if quiet else {0: "normal", 1: "verbose"}.get(verbose, "diagnostic")
    session = start_logging(
        cfg.logging,
        command,
        preset=preset,
        console_stream="stderr" if (json_out or force_stderr) else None,
    )
    try:
        yield cfg, session
    finally:
        session.close()


def _emit(model: Any, json_out: bool, human: str) -> None:
    if json_out:
        typer.echo(model.model_dump_json(indent=2))
    else:
        typer.echo(human)


def _upload_table(upload: dict[str, Any]) -> list[str]:
    state = "promoted" if upload["complete"] else "incomplete"
    lines = [
        "",
        f"  Upload for {upload['snapshot_name']} ({state})",
        "  Batches done / total       Bytes done / total",
        f"  {upload['done']:>12} / {upload['total']:<10} "
        f"{upload['bytes_done']:>10} / {upload['bytes_total']}",
    ]
    if upload["outstanding_batches"]:
        lines.extend(["", "  Outstanding   State    Files       Bytes  Repository"])
        for batch in upload["outstanding_batches"]:
            lines.append(
                f"  {batch['id'][:12]}  {batch['state']:<7} {batch['files']:>6} "
                f"{batch['bytes']:>11}  {batch['repo']}"
            )
    return lines


def render_summary(s: RunSummary) -> str:
    label = {0: "success", 3: "fatal error", 10: "partial success"}.get(s.exit_code, "")
    c = s.counts
    lines = [
        f"repo-snapshot summary: exit {s.exit_code} ({label})"
        + (" [dry run]" if s.dry_run else ""),
        f"  snapshot : {s.snapshot_name or '-'}"
        + (f"  ->  {s.remote_path}" if s.remote_path else ""),
        f"  repos    : {c.discovered} discovered, {c.excluded_by_policy} excluded by policy, "
        f"{c.exported} exported, {c.export_failed} failed, {c.secret_blocked} secret-blocked",
        f"  sync     : {c.synced_ff} fast-forwarded, {c.up_to_date} up to date, "
        f"{c.ahead_local} ahead, {c.needs_human} need attention, {c.sync_errors} errors",
    ]
    if s.archive.moved_to_archive or s.archive.pruned_from_archive or s.archive.would_prune:
        lines.append(
            f"  archive  : moved {s.archive.moved_to_archive or '[]'}, "
            f"pruned {s.archive.pruned_from_archive or s.archive.would_prune or '[]'}"
        )
    if s.repos:
        width = max(len(r.name) for r in s.repos)
        lines.append("")
        lines.append(f"  {'repo'.ljust(width)}  {'sync':<34}  {'export':<14}  files  note")
        for r in s.repos:
            note = r.error or (
                r.sync_detail if r.sync_status.startswith(("NEEDS", "LOCKED")) else ""
            )
            lines.append(
                f"  {r.name.ljust(width)}  {r.sync_status:<34}  {r.export_status:<14}  "
                f"{r.files:>5}  {note[:80]}"
            )
    for e in s.excluded:
        lines.append(f"  excluded : {e['name']} ({e['reason']})")
    if s.upload is not None:
        lines.extend(_upload_table(s.upload))
    for w in s.warnings:
        lines.append(f"  warning  : {w}")
    if s.fatal_error:
        lines.append(f"  FATAL    : {s.fatal_error}")
    lines.append(f"  duration : {s.duration_seconds}s")
    if s.log_path:
        lines.append(f"  log      : {s.log_path}")
    return "\n".join(lines)


def _finish_run(s: RunSummary, json_out: bool) -> None:
    _emit(s, json_out, render_summary(s))
    if s.fatal_error and json_out:
        typer.echo(f"error: {s.fatal_error}", err=True)
    raise typer.Exit(s.exit_code)


@app.command("run")
def run_cmd(
    config: ConfigOpt = None,
    set_: SetOpt = None,
    repos: ReposOpt = None,
    tier: TierOpt = None,
    repo_jobs: RepoJobsOpt = None,
    batch_jobs: BatchJobsOpt = None,
    skip_sync: Annotated[
        bool, typer.Option("--skip-sync", help="Export without fetching.")
    ] = False,
    skip_archive: Annotated[
        bool, typer.Option("--skip-archive", help="Upload without archiving the prior snapshot.")
    ] = False,
    dry_run: DryRunOpt = False,
    json_out: JsonOpt = False,
    verbose: VerboseOpt = 0,
    quiet: QuietOpt = False,
) -> None:
    """Sync, export, scan, upload, promote, archive and prune."""
    from .runner import RunRequest, snapshot_run

    overrides = _job_overrides(set_, repo_jobs, batch_jobs)
    with _session("run", config, overrides, verbose, quiet, json_out) as (cfg, session):
        summary = snapshot_run(
            cfg,
            RunRequest(
                repos=_split(repos),
                tier=tier,
                skip_sync=skip_sync,
                skip_archive=skip_archive,
                dry_run=dry_run,
            ),
            run_id=session.run_id,
            log_path=str(session.path) if session.path else None,
        )
    _finish_run(summary, json_out)


@app.command("sync")
def sync_cmd(
    config: ConfigOpt = None,
    set_: SetOpt = None,
    repos: ReposOpt = None,
    tier: TierOpt = None,
    repo_jobs: RepoJobsOpt = None,
    dry_run: DryRunOpt = False,
    json_out: JsonOpt = False,
    verbose: VerboseOpt = 0,
    quiet: QuietOpt = False,
) -> None:
    """Safely fast-forward clean local repos; export nothing."""
    from .runner import SyncRequest, snapshot_sync

    with _session("sync", config, _job_overrides(set_, repo_jobs), verbose, quiet, json_out) as (
        cfg,
        session,
    ):
        summary = snapshot_sync(
            cfg,
            SyncRequest(repos=_split(repos), tier=tier, dry_run=dry_run),
            run_id=session.run_id,
            log_path=str(session.path) if session.path else None,
        )
    _finish_run(summary, json_out)


@app.command("export")
def export_cmd(
    config: ConfigOpt = None,
    set_: SetOpt = None,
    repos: ReposOpt = None,
    tier: TierOpt = None,
    repo_jobs: RepoJobsOpt = None,
    batch_jobs: BatchJobsOpt = None,
    output_dir: Annotated[
        Path | None,
        typer.Option("--output-dir", help="Keep the staged snapshot in this directory."),
    ] = None,
    no_upload: Annotated[
        bool, typer.Option("--no-upload", help="Stage locally only (requires --output-dir).")
    ] = False,
    dry_run: DryRunOpt = False,
    json_out: JsonOpt = False,
    verbose: VerboseOpt = 0,
    quiet: QuietOpt = False,
) -> None:
    """Export (without syncing) current commits; upload unless --no-upload."""
    from .runner import RunRequest, snapshot_run

    if no_upload and output_dir is None:
        typer.echo("error: --no-upload requires --output-dir", err=True)
        raise typer.Exit(2)
    overrides = _job_overrides(set_, repo_jobs, batch_jobs)
    with _session("export", config, overrides, verbose, quiet, json_out) as (cfg, session):
        summary = snapshot_run(
            cfg,
            RunRequest(
                repos=_split(repos),
                tier=tier,
                skip_sync=True,
                skip_archive=True,
                dry_run=dry_run,
                no_upload=no_upload,
                output_dir=str(output_dir) if output_dir else None,
                mode="export",
            ),
            run_id=session.run_id,
            log_path=str(session.path) if session.path else None,
        )
    _finish_run(summary, json_out)


def _distribution(
    action: distribute.Action,
    config: Path | None,
    set_: list[str] | None,
    json_out: bool,
    *,
    repos: list[str] | None = None,
    tier: int | None = None,
    new: bool = False,
) -> None:
    from . import distribute
    from ._foundation import EXIT_FATAL, EXIT_PARTIAL, Redactor, RunFatal

    try:
        with _session(f"distribute-{action}", config, set_, 0, True, json_out) as (cfg, _):
            ledger = distribute.coordinate(cfg, action, repos=repos, tier=tier, new=new)
            if ledger is None:
                typer.echo(
                    "null"
                    if json_out
                    else "No distribution plan. Run distribute plan with the same config."
                )
                return
            failed = render_distribution(ledger, json_out)
            if action == "run" and failed:
                raise typer.Exit(EXIT_PARTIAL)
    except RunFatal as exc:
        width = max(40, shutil.get_terminal_size().columns)
        for line in Redactor()(f"error: {exc}").splitlines():
            typer.echo(fill(line, width=width, subsequent_indent="  "), err=True)
        raise typer.Exit(EXIT_FATAL) from exc
    except (OSError, ValueError) as exc:
        typer.echo("error: could not read or write the distribution ledger", err=True)
        raise typer.Exit(EXIT_FATAL) from exc


def render_distribution(ledger: distribute.Ledger, json_out: bool) -> bool:
    done = sum(shard.state == "done" for shard in ledger.shards)
    failed = sum(shard.state == "failed" for shard in ledger.shards)
    if ledger.merged:
        label = "merged"
    elif done == len(ledger.shards):
        label = "ready to merge"
    elif failed:
        label = "incomplete"
    elif ledger.prepared:
        label = "in progress"
    else:
        label = "planned"
    lines = [
        f"Distribution {ledger.id[:12]} ({label})",
        f"  {done}/{len(ledger.shards)} repos complete, {failed} failed"
        f" ({ledger.slots} parallel jobs)",
        "",
        f"  {'Wave':<5} {'State':<8} {'Worker':<16} Repository",
    ]
    for shard in ledger.shards:
        line = f"  {shard.wave:<5} {shard.state:<8} {shard.worker:<16} {shard.repo}"
        lines.append(f"{line} ({shard.error})" if shard.error else line)
    if ledger.merged:
        lines.extend(["", f"  Snapshot {ledger.snapshot}"])
    elif failed:
        lines.extend(["", "  Repeat distribute run with the same config and overrides."])
    elif done == len(ledger.shards):
        lines.extend(["", "  Run distribute merge with the same config and overrides."])
    elif not ledger.prepared:
        lines.extend(["", "  Run distribute run with the same config and overrides."])
    _emit(ledger, json_out, "\n".join(lines))
    return bool(failed)


@distribute_app.command("plan")
def distribute_plan(
    config: ConfigOpt = None,
    set_: SetOpt = None,
    repos: ReposOpt = None,
    tier: TierOpt = None,
    new: Annotated[
        bool, typer.Option("--new", help="Create a new plan after the last merge.")
    ] = False,
    json_out: JsonOpt = False,
) -> None:
    """Record repository assignments for configured workers."""
    _distribution("plan", config, set_, json_out, repos=_split(repos), tier=tier, new=new)


@distribute_app.command("run")
def distribute_run(
    config: ConfigOpt = None, set_: SetOpt = None, json_out: JsonOpt = False
) -> None:
    """Upload assigned shards. Repeat to resume after a failure."""
    _distribution("run", config, set_, json_out)


@distribute_app.command("status")
def distribute_status(
    config: ConfigOpt = None, set_: SetOpt = None, json_out: JsonOpt = False
) -> None:
    """Show assigned workers and shard progress."""
    _distribution("status", config, set_, json_out)


@distribute_app.command("merge")
def distribute_merge(
    config: ConfigOpt = None, set_: SetOpt = None, json_out: JsonOpt = False
) -> None:
    """Verify worker ledgers and publish one snapshot and LATEST pointer."""
    _distribution("merge", config, set_, json_out)


@distribute_app.command("worker", hidden=True)
def distribute_worker() -> None:
    from ._foundation import Redactor, RunFatal, start_logging
    from .distribute import WorkerTask, worker

    try:
        task = WorkerTask.model_validate_json(sys.stdin.buffer.read())
        session = start_logging(task.config.logging, "distribute-worker", console_stream="stderr")
        try:
            typer.echo(worker(task))
        finally:
            session.close()
    except RunFatal as exc:
        typer.echo(f"error: {Redactor()(str(exc))}", err=True)
        raise typer.Exit(3) from exc
    except (OSError, ValueError) as exc:
        typer.echo("error: invalid worker request or state", err=True)
        raise typer.Exit(3) from exc


@app.command("archive")
def archive_cmd(
    config: ConfigOpt = None,
    set_: SetOpt = None,
    dry_run: DryRunOpt = False,
    json_out: JsonOpt = False,
    verbose: VerboseOpt = 0,
    quiet: QuietOpt = False,
) -> None:
    """Move superseded snapshots to the archive and apply retention."""
    from .runner import ArchiveRequest, snapshot_archive

    with _session("archive", config, set_, verbose, quiet, json_out) as (cfg, session):
        summary = snapshot_archive(
            cfg,
            ArchiveRequest(dry_run=dry_run),
            run_id=session.run_id,
            log_path=str(session.path) if session.path else None,
        )
    _finish_run(summary, json_out)


@app.command("status")
def status_cmd(
    config: ConfigOpt = None,
    set_: SetOpt = None,
    json_out: JsonOpt = False,
    verbose: VerboseOpt = 0,
    quiet: QuietOpt = False,
) -> None:
    """Show the last run, lock state and the latest remote snapshot."""
    from .runner import snapshot_status

    with _session("status", config, set_, verbose, quiet, json_out) as (cfg, _s):
        report = snapshot_status(cfg)
    last = report.last_run or {}
    human = "\n".join(
        [
            f"state dir   : {report.state_dir}",
            f"lock held   : {report.lock_held}",
            "last run    : "
            + (
                f"{last.get('started_at_utc')} exit {last.get('exit_code')} "
                f"{last.get('snapshot_name') or ''}"
                if last
                else "none"
            ),
            "remote      : "
            + (
                str(report.latest_remote)
                if report.latest_remote
                else f"unavailable ({report.remote_error})"
            ),
        ]
    )
    if report.upload is not None:
        human += "\n" + "\n".join(_upload_table(report.upload))
    _emit(report, json_out, human)


@app.command("doctor")
def doctor_cmd(
    config: ConfigOpt = None,
    set_: SetOpt = None,
    json_out: JsonOpt = False,
    verbose: VerboseOpt = 0,
    quiet: QuietOpt = False,
) -> None:
    """Check tools, configuration, remote reachability and free space."""
    from .runner import snapshot_doctor

    with _session("doctor", config, set_, verbose, quiet, json_out) as (cfg, _s):
        report = snapshot_doctor(cfg)
    human = "\n".join(f"[{c.status:>4}] {c.name}: {c.detail}" for c in report.checks)
    _emit(report, json_out, human)
    raise typer.Exit(report.exit_code)


@config_app.command("show")
def config_show(
    config: ConfigOpt = None,
    set_: SetOpt = None,
    effective: Annotated[
        bool, typer.Option("--effective", help="Include environment and --set overrides.")
    ] = False,
) -> None:
    """Print the layered configuration as TOML."""
    from .config import dump_toml, load_layers, validate_config

    merged, origins = load_layers(config, overrides=set_ or [], include_env_and_flags=effective)
    cfg = validate_config(merged, origins)
    typer.echo(dump_toml(cfg.model_dump(mode="json")))


@logs_app.command("path")
def logs_path(
    config: ConfigOpt = None,
    latest: Annotated[bool, typer.Option("--latest", help="Print the newest log file.")] = False,
) -> None:
    """Print the log root, or the newest log file."""
    from ._foundation import log_root
    from .config import load_config

    root = log_root(load_config(config).logging)
    if not latest:
        typer.echo(str(root))
        return
    pointer = root / "latest"
    if not pointer.is_file():
        typer.echo(f"error: no runs recorded under {root}", err=True)
        raise typer.Exit(3)
    typer.echo(pointer.read_text("utf-8").strip())


@logs_app.command("prune")
def logs_prune(config: ConfigOpt = None, dry_run: DryRunOpt = False) -> None:
    """Delete the oldest indexed logs beyond the retention budget."""
    from ._foundation import prune_logs
    from .config import load_config

    victims = prune_logs(load_config(config).logging, dry_run=dry_run)
    for v in victims:
        typer.echo(("would delete " if dry_run else "deleted ") + str(v))
    typer.echo(f"{len(victims)} log file(s) {'would be ' if dry_run else ''}pruned")


@mcp_app.command("serve")
def mcp_serve(
    config: ConfigOpt = None,
    set_: SetOpt = None,
    transport: Annotated[
        str, typer.Option("--transport", help="stdio or streamable-http.")
    ] = "stdio",
    port: Annotated[int, typer.Option("--port", help="HTTP port (streamable-http only).")] = 8765,
) -> None:
    """Serve the snapshot tools over MCP (needs the [mcp] extra)."""
    if transport not in ("stdio", "streamable-http"):
        typer.echo(f"error: unknown transport {transport!r}", err=True)
        raise typer.Exit(2)
    with _session("mcp-serve", config, set_, 0, False, False, force_stderr=True) as (cfg, _s):
        import importlib.util

        if importlib.util.find_spec("mcp") is None:
            typer.echo("error: the MCP SDK is not installed; install repo-snapshot[mcp]", err=True)
            raise typer.Exit(3)
        from ._foundation import get_logger
        from .mcp_server import serve

        get_logger().info("mcp_serve", transport=transport)
        serve(cfg, transport=transport, port=port, config_path=str(config) if config else None)


@mcp_app.command("call")
def mcp_call(
    tool: Annotated[str, typer.Argument(help="Tool name, e.g. snapshot_status.")],
    arg_json: Annotated[
        str, typer.Option("--arg-json", help="Tool arguments as a JSON object.")
    ] = "{}",
    config: ConfigOpt = None,
) -> None:
    """Call an MCP tool through the same dispatcher the server uses."""
    from .mcp_server import dispatch

    try:
        args = json.loads(arg_json)
    except json.JSONDecodeError as exc:
        typer.echo(f"error: --arg-json is not valid JSON: {exc}", err=True)
        raise typer.Exit(2) from None
    if config is not None and isinstance(args, dict):
        args.setdefault("config_path", str(config))
    result = dispatch(tool, args)
    typer.echo(json.dumps(result, indent=2))
    if result.get("ok"):
        raise typer.Exit(0)
    raise typer.Exit(
        2 if result.get("error", {}).get("code") in {"invalid_arguments", "unknown_tool"} else 3
    )


@plugin_app.command("generate")
def plugin_generate(
    host: Annotated[str, typer.Option("--host", help="claude, codex or agy.")],
    out: Annotated[Path, typer.Option("--out", help="Directory to write the plugin files into.")],
) -> None:
    """Write plugin files for one client into --out (nothing else is touched)."""
    from ._foundation import ConfigError
    from .plugin_gen import generate

    try:
        written = generate(host, out)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(78) from None
    for p in written:
        typer.echo(str(p))


@plugin_app.command("path")
def plugin_path(host: Annotated[str, typer.Option("--host", help="claude, codex or agy.")]) -> None:
    """Print the packaged template directory for one client (read-only)."""
    from ._foundation import ConfigError
    from .plugin_gen import template_path

    try:
        typer.echo(str(template_path(host)))
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(78) from None


def main() -> None:
    from ._foundation import ConfigError

    try:
        app(standalone_mode=True)
    except ConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        sys.exit(78)


if __name__ == "__main__":  # pragma: no cover
    main()
