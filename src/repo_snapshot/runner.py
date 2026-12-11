"""Bounded parallel orchestrator and the typed core operations behind CLI and MCP.

Phases: A pre-flight (serial, fail-fast), B per-repo workers (parallel, isolated, a failure
never leaves its repo), C manifest, upload, atomic promotion and retention (serial), D summary.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from ._foundation import (
    EXIT_FATAL,
    EXIT_OK,
    EXIT_PARTIAL,
    FileLock,
    Redactor,
    RunFatal,
    atomic_write_text,
    bound_context,
    get_logger,
    lock_is_held,
    run_cmd_sync,
    utc_now,
    which,
)
from .config import SnapshotConfig
from .discovery import DiscoveryResult, RepoCandidate, discover_repos
from .export import BLOCKED_SECRET, EXPORTED, FAILED, export_repo, plan_export
from .manifest import (
    ManifestInput,
    RepoResult,
    render_manifest_json,
    render_manifest_md,
    render_marker,
    sha256_text,
    totals,
)
from .remote import Rclone, completed_snapshots, plan_upload, promote_and_archive
from .retention import RetentionResult, apply_retention
from .secrets import SCRUBBED
from .sync import NEEDS_ATTENTION, SyncResult, sync_repo
from .upload import read_upload_summary

log = get_logger("runner")


# ---------------------------------------------------------------------------
# request / result models
# ---------------------------------------------------------------------------


class _Req(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config_path: str | None = None


class RunRequest(_Req):
    repos: list[str] | None = None
    skip_sync: bool = False
    skip_archive: bool = False
    dry_run: bool = False
    no_upload: bool = False
    output_dir: str | None = None
    mode: Literal["run", "sync", "export"] = "run"


class SyncRequest(_Req):
    repos: list[str] | None = None
    dry_run: bool = False


class ArchiveRequest(_Req):
    dry_run: bool = False


class StatusRequest(_Req):
    pass


class DoctorRequest(_Req):
    pass


class Counts(BaseModel):
    discovered: int = 0
    excluded_by_policy: int = 0
    synced_ff: int = 0
    up_to_date: int = 0
    ahead_local: int = 0
    needs_human: int = 0
    sync_errors: int = 0
    exported: int = 0
    export_failed: int = 0
    secret_blocked: int = 0


class Totals(BaseModel):
    files: int = 0
    excluded_files: int = 0
    raw_bytes: int = 0
    zip_bytes: int = 0


class ArchiveInfo(BaseModel):
    moved_to_archive: list[str] = Field(default_factory=list)
    pruned_from_archive: list[str] = Field(default_factory=list)
    would_prune: list[str] = Field(default_factory=list)
    kept_in_archive: int = 0
    remote_free_gib: float | None = None


class RunSummary(BaseModel):
    schema_version: int = 1
    run_id: str = ""
    started_at_utc: str = ""
    finished_at_utc: str = ""
    duration_seconds: float = 0.0
    snapshot_name: str | None = None
    remote_path: str | None = None
    output_dir: str | None = None
    dry_run: bool = False
    exit_code: int = EXIT_OK
    fatal_error: str | None = None
    housekeeping_failed: bool = False
    log_path: str | None = None
    counts: Counts = Field(default_factory=Counts)
    totals: Totals = Field(default_factory=Totals)
    archive: ArchiveInfo = Field(default_factory=ArchiveInfo)
    warnings: list[str] = Field(default_factory=list)
    excluded: list[dict[str, str]] = Field(default_factory=list)
    repos: list[RepoResult] = Field(default_factory=list)
    upload: dict[str, Any] | None = None


class Check(BaseModel):
    name: str
    status: Literal["ok", "warn", "fail"]
    detail: str = ""


class DoctorReport(BaseModel):
    ok: bool
    checks: list[Check]
    exit_code: int = EXIT_OK


class StatusReport(BaseModel):
    last_run: dict[str, Any] | None = None
    lock_held: bool = False
    latest_remote: dict[str, str] | None = None
    remote_error: str | None = None
    state_dir: str = ""
    upload: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def snapshot_timestamp(cfg: SnapshotConfig, now_utc: datetime) -> tuple[str, datetime]:
    when = now_utc.astimezone() if cfg.remote.timestamp_timezone == "local" else now_utc
    return when.strftime("%Y%m%d-%H%M%S"), when


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def exit_code_for(summary: RunSummary) -> int:
    if summary.fatal_error:
        return EXIT_FATAL
    for r in summary.repos:
        if r.sync_status in NEEDS_ATTENTION or r.export_status in (FAILED, BLOCKED_SECRET):
            return EXIT_PARTIAL
    return EXIT_PARTIAL if summary.housekeeping_failed else EXIT_OK


def compute_counts(repos: list[RepoResult], discovery: DiscoveryResult) -> Counts:
    c = Counts(discovered=len(discovery.repos), excluded_by_policy=discovery.excluded_by_policy)
    for r in repos:
        s = r.sync_status
        c.synced_ff += s == "FAST_FORWARDED"
        c.up_to_date += s == "UP_TO_DATE"
        c.ahead_local += s == "AHEAD_LOCAL"
        c.needs_human += s.startswith("NEEDS_HUMAN") or s == "LOCKED"
        c.sync_errors += s == "SYNC_ERROR"
        c.exported += r.export_status == EXPORTED
        c.export_failed += r.export_status == FAILED
        c.secret_blocked += r.export_status == BLOCKED_SECRET
    return c


def write_last_run(cfg: SnapshotConfig, summary: RunSummary) -> None:
    atomic_write_text(cfg.state_dir / "last-run.json", summary.model_dump_json(indent=2) + "\n")


# ---------------------------------------------------------------------------
# phase A: pre-flight
# ---------------------------------------------------------------------------


@dataclass
class Preflight:
    scanner_path: str | None
    rclone: Rclone | None
    warnings: list[str]


def preflight(cfg: SnapshotConfig, req: RunRequest) -> Preflight:
    warnings: list[str] = []
    if which("git") is None:
        raise RunFatal("git is not installed or not on PATH")
    needs_export = req.mode in ("run", "export")
    needs_remote = needs_export and not (req.no_upload and not req.dry_run)
    scanner: str | None = None
    if needs_export and cfg.secret_scan.enabled:
        scanner = which(cfg.secret_scan.tool)
        if scanner is None:
            msg = f"{cfg.secret_scan.tool} is not installed or not on PATH"
            if cfg.secret_scan.required:
                raise RunFatal(msg + " (secret_scan.required = true)")
            warnings.append(msg + "; only the filename guard will run")
    rc: Rclone | None = None
    if needs_remote:
        if which("rclone") is None:
            raise RunFatal("rclone is not installed or not on PATH")
        rc = Rclone(cfg)
        rc.probe_root()
    return Preflight(scanner, rc, warnings)


def _check_disk(cfg: SnapshotConfig, parent: Path) -> None:
    free_mib = shutil.disk_usage(parent).free // (1024 * 1024)
    if free_mib < cfg.export.min_local_free_mib:
        raise RunFatal(
            f"only {free_mib} MiB free under {parent}; export.min_local_free_mib = "
            f"{cfg.export.min_local_free_mib}"
        )


# ---------------------------------------------------------------------------
# phase B: per-repo worker
# ---------------------------------------------------------------------------


async def _process_repo(
    cand: RepoCandidate,
    cfg: SnapshotConfig,
    req: RunRequest,
    staging: Path | None,
    scanner: str | None,
    sem: asyncio.Semaphore,
    abort: asyncio.Event,
) -> tuple[RepoResult, list[str]]:
    nice = cfg.execution.nice
    warnings: list[str] = []
    result = RepoResult(name=cand.name, remote_url=cand.remote_url)
    async with sem:
        started = time.monotonic()
        with bound_context(repo=cand.name):
            try:
                classify_only = req.skip_sync or req.dry_run or not cfg.sync.enabled
                sync: SyncResult = await sync_repo(
                    cand.path, cfg, mode="classify" if classify_only else "full", nice=nice
                )
                result.sync_status, result.sync_detail = sync.status, sync.detail
                log.info("synced", status=sync.status, detail=sync.detail)
                if req.mode == "sync":
                    return result, warnings
                if abort.is_set():
                    result.export_status, result.error = "SKIPPED", "run aborted"
                    return result, warnings
                if req.dry_run:
                    outcome = await plan_export(cand, sync, cfg)
                else:
                    assert staging is not None
                    outcome = await export_repo(
                        cand, sync, cfg, staging, nice=nice, scanner_path=scanner
                    )
                result.export_status = outcome.status
                result.export_ref = outcome.ref_label
                result.commit_sha, result.commit_date = outcome.commit_sha, outcome.commit_date
                result.latest_subject = outcome.latest_subject
                result.files, result.excluded_files = outcome.files, outcome.excluded_files
                result.export_exclude_paths = outcome.exclude_globs
                result.raw_bytes, result.zip_bytes = outcome.raw_bytes, outcome.zip_bytes
                result.zip_sha256, result.error = outcome.zip_sha256, outcome.error
                if (scan := outcome.scan) is not None:
                    result.secret_scan_status = scan.status
                    if scan.warning:
                        warnings.append(scan.warning)
                    if scan.status == SCRUBBED:
                        result.scrubbed_findings = scan.findings
                        warnings.extend(f"{cand.name}: scrubbed {f}" for f in scan.findings[:5])
                        if len(scan.findings) > 5:
                            detail = (
                                "manifest.json"
                                if cfg.export.emit_json_manifest
                                else "the JSON summary"
                            )
                            warnings.append(
                                f"{cand.name}: {len(scan.findings)} findings scrubbed "
                                f"({scan.dropped_files} files omitted). See {detail}."
                            )
                        for finding in scan.findings:
                            log.debug(
                                "finding_scrubbed",
                                rule=finding.rule,
                                path=finding.file,
                                line=finding.line,
                                fingerprint=finding.line_hash,
                            )
                if outcome.status == BLOCKED_SECRET and cfg.secret_scan.on_finding == "fail_run":
                    abort.set()
                if outcome.status == FAILED:
                    log.warning("export_failed", error=outcome.error)
            except Exception as exc:  # worker boundary: never take down sibling repos
                result.export_status = (
                    FAILED if result.export_status == "SKIPPED" else (result.export_status)
                )
                result.error = f"{type(exc).__name__}: {exc}"
                log.error("worker_failed", error=result.error)
            finally:
                result.duration_seconds = round(time.monotonic() - started, 2)
                log.info(
                    "repo_done",
                    sync=result.sync_status,
                    export=result.export_status,
                    seconds=result.duration_seconds,
                )
    return result, warnings


# ---------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------


async def _run_async(cfg: SnapshotConfig, req: RunRequest, summary: RunSummary) -> None:
    pre = preflight(cfg, req)
    summary.warnings += pre.warnings
    if req.skip_sync or req.dry_run or not cfg.sync.enabled:
        summary.warnings.append(
            "no fetch was performed (dry run, --skip-sync or sync disabled); "
            "sync statuses and exported commits reflect the last fetched remote refs"
        )
    discovery = await asyncio.to_thread(discover_repos, cfg, only=req.repos)
    summary.excluded = [{"name": e.name, "reason": e.reason} for e in discovery.excluded]
    log.info("discovered", repos=len(discovery.repos), excluded=len(discovery.excluded))

    staging: Path | None = None
    own_staging = False
    if req.mode != "sync" and not req.dry_run:
        if req.output_dir:
            staging = Path(req.output_dir).expanduser().resolve()
            if (staging / "snapshot").exists():
                raise RunFatal(f"output directory already contains a snapshot: {staging}")
            staging.mkdir(parents=True, exist_ok=True)
        else:
            parent = Path(cfg.export.staging_root).expanduser() if cfg.export.staging_root else None
            if parent:
                parent.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix="repo-snapshot-", dir=parent))
            own_staging = True
        _check_disk(cfg, staging)
    try:
        sem = asyncio.Semaphore(cfg.execution.max_workers)
        abort = asyncio.Event()
        outcomes = await asyncio.gather(
            *(
                _process_repo(c, cfg, req, staging, pre.scanner_path, sem, abort)
                for c in discovery.repos
            )
        )
        summary.repos = sorted((r for r, _ in outcomes), key=lambda r: r.name)
        for _, warns in outcomes:
            for w in warns:
                if w not in summary.warnings:
                    summary.warnings.append(w)
        summary.counts = compute_counts(summary.repos, discovery)
        t = totals(summary.repos)
        summary.totals = Totals(
            files=t["files"],
            excluded_files=t["excluded_files"],
            raw_bytes=t["raw_bytes"],
            zip_bytes=t["zip_bytes"],
        )
        if req.mode == "sync":
            return

        blocked = [r for r in summary.repos if r.export_status == BLOCKED_SECRET]
        if blocked and cfg.secret_scan.on_finding == "fail_run":
            raise RunFatal(
                "secret policy fail_run: " + "; ".join(f"{r.name}: {r.error}" for r in blocked[:3])
            )
        exported = [r for r in summary.repos if r.exported]
        if req.dry_run:
            if pre.rclone is not None:
                _plan_remote(cfg, pre.rclone, summary)
            return
        if not exported:
            raise RunFatal("no repository was exported; the previous snapshot was left untouched")

        assert staging is not None
        now = utc_now()
        ts, when = snapshot_timestamp(cfg, now)
        name = f"{cfg.remote.snapshot_prefix}{ts}"
        upload = None
        if pre.rclone is not None:
            archiving = not req.skip_archive and cfg.retention.archive_previous_on_promote
            scope = sha256_text(
                json.dumps(
                    [
                        cfg.remote_root,
                        cfg.remote.snapshot_prefix,
                        str(cfg.projects_dir.resolve()),
                        req.mode,
                        archiving,
                        sorted(set(req.repos)) if req.repos is not None else None,
                    ]
                )
            )
            upload = await asyncio.to_thread(
                plan_upload,
                pre.rclone,
                ts,
                now,
                scope=scope,
                archiving=archiving,
                allow_legacy=req.repos is None,
            )
            name = upload.snapshot_name
            now = datetime.fromisoformat(upload.created_at)
            _, when = snapshot_timestamp(cfg, now)
        summary.snapshot_name = name
        snap = staging / "snapshot"
        include_tree = cfg.export.emit_browsable_tree
        mi = ManifestInput(
            name,
            now,
            summary.repos,
            [(e["name"], e["reason"]) for e in summary.excluded],
            list(summary.warnings),
        )
        (snap / cfg.retention.managed_marker).write_text(render_marker(name, now), "utf-8")
        (snap / "MANIFEST.md").write_text(
            render_manifest_md(mi, include_tree=include_tree), "utf-8"
        )
        if cfg.export.emit_json_manifest:
            (snap / "manifest.json").write_text(
                render_manifest_json(mi, include_tree=include_tree), "utf-8"
            )
        if req.output_dir and (req.no_upload or pre.rclone is None):
            summary.output_dir = str(snap)
            return
        assert pre.rclone is not None
        expected = [cfg.retention.managed_marker, "MANIFEST.md"]
        if cfg.export.emit_json_manifest:
            expected.append("manifest.json")
        if cfg.export.emit_zips:
            expected += [f"zips/{r.name}.zip" for r in exported]
        stop_upload = Event()
        uploading = asyncio.create_task(
            asyncio.to_thread(
                promote_and_archive,
                pre.rclone,
                cfg,
                snap,
                ts,
                when,
                expected_files=expected,
                repo_count=len(exported),
                total_bytes=totals(summary.repos, include_tree=include_tree)["total_bytes"],
                archive_previous=not req.skip_archive,
                progress=upload,
                stop=stop_upload,
            )
        )
        try:
            promoted = await asyncio.shield(uploading)
        except asyncio.CancelledError:
            # Keep the staging files and run lock until active copies have recorded their outcomes.
            stop_upload.set()
            await asyncio.gather(uploading, return_exceptions=True)
            raise
        finally:
            assert upload is not None
            summary.upload = upload.summary()
        summary.remote_path = promoted.remote_path
        summary.archive = ArchiveInfo(
            moved_to_archive=promoted.moved_to_archive,
            pruned_from_archive=promoted.retention.pruned,
            kept_in_archive=promoted.retention.kept,
            remote_free_gib=promoted.remote_free_gib,
        )
        summary.warnings += promoted.warnings
        summary.housekeeping_failed = promoted.housekeeping_failed
        if req.output_dir:
            summary.output_dir = str(snap)
    finally:
        if own_staging and staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        elif staging is not None:
            shutil.rmtree(staging / "work", ignore_errors=True)


def _plan_remote(cfg: SnapshotConfig, rc: Rclone, summary: RunSummary) -> None:
    try:
        current = completed_snapshots(rc)
        summary.archive.moved_to_archive = sorted(current)
        planned = apply_retention(
            rc,
            cfg.remote,
            cfg.retention,
            active_count=1,
            remote_free_gib=rc.free_gib(),
            dry_run=True,
        )
        summary.archive.would_prune = planned.planned
        summary.archive.kept_in_archive = planned.kept
    except RunFatal as exc:
        summary.warnings.append(f"remote plan unavailable: {exc}")


@contextmanager
def _sigterm_as_fatal() -> Iterator[None]:
    """Turn SIGTERM (a service manager's start or stop timeout) into ``RunFatal``.

    The run then reaches its normal ending: the summary is logged and ``last-run.json``
    records the kill, instead of the previous run's record standing as the latest.
    """

    def _raise(signum: int, _frame: object) -> None:
        raise RunFatal(
            f"terminated by signal {signal.Signals(signum).name} before the run finished"
        )

    try:
        previous = signal.signal(signal.SIGTERM, _raise)
    except ValueError:  # not the main thread, so no handler can be installed
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _execute(cfg: SnapshotConfig, req: RunRequest, run_id: str, log_path: str | None) -> RunSummary:
    started = utc_now()
    summary = RunSummary(
        run_id=run_id, started_at_utc=_iso(started), dry_run=req.dry_run, log_path=log_path
    )
    t0 = time.monotonic()
    lock = FileLock(cfg.state_dir / "run.lock")
    try:
        if not lock.acquire(cfg.execution.lock_wait_seconds):
            raise RunFatal(
                f"another repo-snapshot run holds {cfg.state_dir / 'run.lock'} "
                f"(waited {cfg.execution.lock_wait_seconds:g}s)"
            )
        with _sigterm_as_fatal():
            asyncio.run(_run_async(cfg, req, summary))
    except RunFatal as exc:
        summary.fatal_error = Redactor()(str(exc))
        log.error("run_fatal", error=summary.fatal_error, auth=getattr(exc, "auth", False))
    except Exception as exc:  # last-resort: still produce a summary and exit 3
        summary.fatal_error = Redactor()(f"{type(exc).__name__}: {exc}")
        log.error("run_crashed", error=summary.fatal_error)
    finally:
        lock.release()
    finished = utc_now()
    summary.finished_at_utc = _iso(finished)
    summary.duration_seconds = round(time.monotonic() - t0, 2)
    summary.exit_code = exit_code_for(summary)
    c = summary.counts
    log.info(
        "run_summary",
        exit_code=summary.exit_code,
        snapshot=summary.snapshot_name,
        discovered=c.discovered,
        exported=c.exported,
        export_failed=c.export_failed,
        secret_blocked=c.secret_blocked,
        needs_human=c.needs_human,
        sync_errors=c.sync_errors,
        fatal=summary.fatal_error,
        warnings=len(summary.warnings),
    )
    if not req.dry_run:
        try:
            write_last_run(cfg, summary)
        except OSError as exc:
            summary.warnings.append(f"could not write last-run.json: {exc}")
    return summary


def snapshot_run(
    cfg: SnapshotConfig, req: RunRequest, *, run_id: str = "", log_path: str | None = None
) -> RunSummary:
    """Run sync, export, scan, upload, archive and retention (or the subset ``req.mode`` names)."""
    return _execute(cfg, req, run_id or f"{utc_now():%Y%m%dT%H%M%SZ}-{os.getpid()}", log_path)


def snapshot_sync(
    cfg: SnapshotConfig, req: SyncRequest, *, run_id: str = "", log_path: str | None = None
) -> RunSummary:
    return snapshot_run(
        cfg,
        RunRequest(repos=req.repos, dry_run=req.dry_run, mode="sync"),
        run_id=run_id,
        log_path=log_path,
    )


def snapshot_archive(
    cfg: SnapshotConfig, req: ArchiveRequest, *, run_id: str = "", log_path: str | None = None
) -> RunSummary:
    """Archive superseded snapshots and apply retention, without exporting anything."""
    started = utc_now()
    summary = RunSummary(
        run_id=run_id or f"{started:%Y%m%dT%H%M%SZ}-{os.getpid()}",
        started_at_utc=_iso(started),
        dry_run=req.dry_run,
        log_path=log_path,
    )
    lock = FileLock(cfg.state_dir / "run.lock")
    try:
        if not lock.acquire(cfg.execution.lock_wait_seconds):
            raise RunFatal("another repo-snapshot run is active")
        if which("rclone") is None:
            raise RunFatal("rclone is not installed or not on PATH")
        rc = Rclone(cfg)
        rc.probe_root()
        current = completed_snapshots(rc)
        superseded = current[:-1]
        if req.dry_run:
            summary.archive.moved_to_archive = superseded
        else:
            for n in superseded:
                rc.moveto(n, f"{cfg.remote.archive_subpath}/{n}")
                summary.archive.moved_to_archive.append(n)
        res: RetentionResult = apply_retention(
            rc,
            cfg.remote,
            cfg.retention,
            active_count=1 if current else 0,
            remote_free_gib=rc.free_gib(),
            dry_run=req.dry_run,
        )
        summary.archive.pruned_from_archive = res.pruned
        summary.archive.would_prune = res.planned if req.dry_run else []
        summary.archive.kept_in_archive = res.kept
        summary.archive.remote_free_gib = rc.free_gib()
        summary.warnings += res.errors
        summary.housekeeping_failed = bool(res.errors)
    except RunFatal as exc:
        summary.fatal_error = Redactor()(str(exc))
    finally:
        lock.release()
    summary.finished_at_utc = _iso(utc_now())
    summary.exit_code = exit_code_for(summary)
    return summary


# ---------------------------------------------------------------------------
# status and doctor
# ---------------------------------------------------------------------------


def snapshot_status(cfg: SnapshotConfig, req: StatusRequest | None = None) -> StatusReport:
    report = StatusReport(state_dir=str(cfg.state_dir))
    last = cfg.state_dir / "last-run.json"
    if last.is_file():
        try:
            report.last_run = json.loads(last.read_text("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            report.remote_error = f"cannot read last-run.json: {exc}"
    report.lock_held = lock_is_held(cfg.state_dir / "run.lock")
    try:
        report.upload = read_upload_summary(cfg.state_dir)
    except (ValueError, OSError):
        report.remote_error = "cannot read progress.json"
    if which("rclone") is not None:
        try:
            text = Rclone(cfg).cat(cfg.remote.latest_pointer_filename)
            report.latest_remote = {
                k.strip("- ").strip(): v.strip()
                for k, _, v in (ln.partition(":") for ln in text.splitlines()[:8] if ":" in ln)
            }
        except RunFatal as exc:
            report.remote_error = str(exc)
    return report


def _version(argv: list[str]) -> str | None:
    res = run_cmd_sync(argv, timeout=15)
    if not res.ok:
        return None
    return (res.out or res.err).splitlines()[0][:120] if (res.out or res.err) else "unknown"


def snapshot_doctor(cfg: SnapshotConfig, req: DoctorRequest | None = None) -> DoctorReport:
    checks = [Check(name="config", status="ok", detail="valid")]
    checks.append(Check(name="package", status="ok", detail=f"repo-snapshot {__version__}"))
    git_v = _version(["git", "--version"]) if which("git") else None
    checks.append(Check(name="git", status="ok" if git_v else "fail", detail=git_v or "not found"))
    rclone_v = _version(["rclone", "version"]) if which("rclone") else None
    checks.append(
        Check(name="rclone", status="ok" if rclone_v else "fail", detail=rclone_v or "not found")
    )
    tool = cfg.secret_scan.tool
    scan_v = _version([tool, "version"]) if which(tool) else None
    if scan_v:
        checks.append(Check(name=tool, status="ok", detail=scan_v))
    else:
        level = "fail" if cfg.secret_scan.enabled and cfg.secret_scan.required else "warn"
        checks.append(Check(name=tool, status=level, detail="not found"))
    if rclone_v:
        rc = Rclone(cfg)
        try:
            rc.probe_root()
            checks.append(Check(name="remote", status="ok", detail=cfg.remote_root))
            free = rc.free_gib()
            if free is None:
                checks.append(Check(name="remote_space", status="warn", detail="unavailable"))
            else:
                low = free < cfg.retention.min_remote_free_gib
                checks.append(
                    Check(
                        name="remote_space",
                        status="warn" if low else "ok",
                        detail=f"{free:.1f} GiB free",
                    )
                )
        except RunFatal as exc:
            checks.append(Check(name="remote", status="fail", detail=str(exc)))
    checks.append(
        Check(
            name="rclone_client_id",
            status="warn",
            detail="not checked: rclone credentials are never read by this tool",
        )
    )
    try:
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        probe = cfg.state_dir / ".doctor-probe"
        probe.write_text("ok", "utf-8")
        probe.unlink()
        checks.append(Check(name="state_dir", status="ok", detail=str(cfg.state_dir)))
    except OSError as exc:
        checks.append(Check(name="state_dir", status="fail", detail=str(exc)))
    ok = not any(c.status == "fail" for c in checks)
    return DoctorReport(ok=ok, checks=checks, exit_code=EXIT_OK if ok else EXIT_FATAL)
