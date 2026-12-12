"""Coordinate disjoint repo uploads using the existing per-batch journal."""

from __future__ import annotations

import json
import shlex
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, TypeAdapter

from . import __version__
from ._foundation import FileLock, RunFatal, atomic_write_text, run_cmd_sync, utc_now
from .config import SnapshotConfig
from .discovery import discover_repos, normalize_remote
from .manifest import ManifestInput, RepoResult, sha256_text, totals, write_snapshot_metadata
from .remote import (
    BATCH_MARKER_TEXT,
    SYNC_MARKER,
    PromoteResult,
    Rclone,
    finish_promotion,
    plan_upload,
    publish_snapshot,
)
from .runner import RunRequest, snapshot_run, snapshot_timestamp
from .upload import Batch, UploadProgress, inventory, upload_batches

Action = Literal["plan", "run", "status", "merge"]


class ShardResult(BaseModel):
    repo: RepoResult
    warnings: list[str] = Field(default_factory=list)
    batches: dict[str, Batch] = Field(default_factory=dict)


class Shard(BaseModel):
    repo: str = Field(pattern=r"^[^./\\][^/\\]*$")
    origin: str
    worker: str
    wave: int
    state: Literal["pending", "running", "failed", "done"] = "pending"
    error: str | None = None
    result: ShardResult | None = None


class Ledger(BaseModel):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    config_digest: str
    repos: list[str] | None = None
    tier: int | None = None
    slots: int = Field(ge=1)
    shards: list[Shard]
    prepared: bool = False
    snapshot: str | None = None
    created_at: datetime | None = None
    merged: bool = False

    @property
    def target(self) -> str:
        return f".distributed-{self.id}"


class WorkerTask(BaseModel):
    version: str = __version__
    config: SnapshotConfig
    worker: str
    repos: list[str] | None = None
    tier: int | None = None
    job: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    shard: Shard | None = None
    slots: int = Field(default=1, ge=1)


def _save(path: Path, value: BaseModel) -> None:
    payload = value.model_dump_json(indent=2) + "\n"
    if not path.is_file() or path.read_text("utf-8") != payload:
        atomic_write_text(path, payload)


def ledger_path(cfg: SnapshotConfig) -> Path:
    return cfg.state_dir / "distribution" / "plan.json"


def read_ledger(cfg: SnapshotConfig) -> Ledger | None:
    path = ledger_path(cfg)
    if path.is_file():
        return Ledger.model_validate_json(path.read_bytes())
    return None


def coordinate(
    cfg: SnapshotConfig,
    action: Action,
    *,
    repos: list[str] | None = None,
    tier: int | None = None,
    new: bool = False,
) -> Ledger | None:
    """Run one coordinator action against the state directory's active plan."""
    if action == "status":
        return read_ledger(cfg)
    if action not in ("plan", "run", "merge"):
        raise ValueError("unknown distribution action")
    with FileLock(cfg.state_dir / "run.lock") as lock:
        if not lock.acquire(cfg.execution.lock_wait_seconds):
            raise RunFatal("another repo-snapshot command holds the run lock")
        ledger = read_ledger(cfg)
        if action == "plan":
            return _plan(cfg, ledger, repos, tier, new)
        if ledger is None:
            raise RunFatal("no distribution plan. Run distribute plan first")
        if _config_digest(cfg) != ledger.config_digest:
            raise RunFatal(
                "configuration differs from the saved plan. Restore the original settings"
            )
        return _run(cfg, ledger) if action == "run" else _merge(cfg, ledger)


def _config_digest(cfg: SnapshotConfig) -> str:
    return sha256_text(json.dumps(cfg.model_dump(mode="json", exclude={"logging"}), sort_keys=True))


def _origin_digest(url: str) -> str:
    return sha256_text(normalize_remote(url))


def _call(task: WorkerTask) -> bytes:
    cfg = task.config
    destination = cfg.distribute.workers[task.worker].ssh
    cmd = ["repo-snapshot", "distribute", "worker"]
    if destination == "local":
        argv = [sys.executable, "-m", "repo_snapshot.cli", *cmd[1:]]
    else:
        argv = ["ssh", "-T", "-o", "BatchMode=yes", "--", destination, shlex.join(cmd)]
    response = run_cmd_sync(
        argv,
        input_bytes=task.model_dump_json().encode(),
        timeout=cfg.distribute.worker_timeout_seconds,
    )
    if not response.ok:
        raise RunFatal(f"worker {task.worker} failed (exit {response.returncode})")
    return response.stdout


def _plan(
    cfg: SnapshotConfig,
    current: Ledger | None,
    repos: list[str] | None,
    tier: int | None,
    new: bool,
) -> Ledger:
    digest = _config_digest(cfg)
    if current is not None and not new:
        if (current.config_digest, current.repos, current.tier) != (digest, repos, tier):
            raise RunFatal("a plan already exists with different settings or selection")
        return current
    if current is not None and not current.merged:
        raise RunFatal("finish the current distribution before creating a new plan")
    workers = cfg.distribute.workers
    if not workers:
        raise RunFatal("configure at least one distribute.workers entry")
    remote = cfg.remote
    if not remote.tpslimit or not cfg.export.emit_json_manifest:
        raise RunFatal("distribution requires remote.tpslimit > 0 and export.emit_json_manifest")
    marker = cfg.retention.managed_marker
    if Path(marker).name != marker or marker in {
        "",
        ".",
        "..",
        "MANIFEST.md",
        "manifest.json",
        SYNC_MARKER,
    }:
        raise RunFatal("distribution requires a distinct, bare retention.managed_marker filename")
    slots = min(cfg.execution.repo_parallelism, remote.batch_parallelism, remote.transfers)
    catalogs = {}
    origins: dict[str, str] = {}
    for worker in sorted(workers):
        catalog = TypeAdapter(dict[str, str]).validate_json(
            _call(WorkerTask(config=cfg, worker=worker, repos=repos, tier=tier))
        )
        catalogs[worker] = catalog
        for repo, origin in catalog.items():
            if not repo.isprintable() or "/" in repo or "\\" in repo or repo.startswith("."):
                raise RunFatal("a selected repository name contains an unsupported character")
            if origins.setdefault(repo, origin) != origin:
                raise RunFatal(f"workers disagree about the origin of {repo}")
    if not origins:
        raise RunFatal("no repositories match the selection on the configured workers")
    rank = cfg.source.priority_order()
    fallback = (len(cfg.source.priority) + 1, 0)
    shards = []
    wave = 1
    used: dict[str, int] = {}
    for repo in sorted(origins, key=lambda name: (rank.get(name, fallback), name)):
        eligible = [
            worker
            for worker in catalogs
            if repo in catalogs[worker]
            and (not workers[worker].repos or repo in workers[worker].repos)
        ]
        if not eligible:
            raise RunFatal(f"no eligible worker for {repo}")
        free = [worker for worker in eligible if used.get(worker, 0) < workers[worker].max_jobs]
        if sum(used.values()) == slots or not free:
            wave += 1
            used.clear()
            free = eligible
        worker = min(free, key=lambda w: (used.get(w, 0), w))
        used[worker] = used.get(worker, 0) + 1
        shards.append(Shard(repo=repo, origin=origins[repo], worker=worker, wave=wave))
    ledger = Ledger(
        id=uuid4().hex, config_digest=digest, repos=repos, tier=tier, slots=slots, shards=shards
    )
    _save(ledger_path(cfg), ledger)
    return ledger


def _receipt_paths(cfg: SnapshotConfig, shard: Shard, result: ShardResult) -> set[str]:
    paths = [path for batch in result.batches.values() for path in batch.files]
    tree = f"repos/{shard.repo}/"
    zip_path = f"zips/{shard.repo}.zip"
    tree_paths = [path for path in paths if path.startswith(tree)]
    want_tree = result.repo.files if cfg.export.emit_browsable_tree else 0
    want_zip = int(cfg.export.emit_zips)
    valid = (
        result.repo.exported
        and result.repo.name == shard.repo
        and _origin_digest(result.repo.remote_url) == shard.origin
        and all(
            batch.state == "done" and batch.group == shard.repo for batch in result.batches.values()
        )
        and len(paths) == len(set(paths)) == want_tree + want_zip
        and len(tree_paths) == want_tree
        and paths.count(zip_path) == want_zip
        and all(".." not in Path(path).parts for path in paths)
    )
    if not valid:
        raise RunFatal(f"worker {shard.worker} returned an invalid ledger for {shard.repo}")
    return set(paths)


def _run(cfg: SnapshotConfig, ledger: Ledger) -> Ledger:
    """Persist each wave before dispatch, and do not advance after an ambiguous worker exit."""
    if ledger.merged:
        return ledger
    path = ledger_path(cfg)
    if not ledger.prepared:
        rc = Rclone(cfg)
        rc.probe_root()
        rc.write_text_if_changed(f"{ledger.target}/{SYNC_MARKER}", BATCH_MARKER_TEXT + "\n")
        folders = rc.lsf(ledger.target, dirs_only=True)
        for folder, enabled in (
            ("repos", cfg.export.emit_browsable_tree),
            ("zips", cfg.export.emit_zips),
        ):
            if enabled and folder not in folders:
                rc.mkdir(f"{ledger.target}/{folder}")
        ledger.prepared = True
        _save(path, ledger)

    def upload(shard: Shard) -> ShardResult:
        request = WorkerTask(
            config=cfg, worker=shard.worker, job=ledger.id, shard=shard, slots=ledger.slots
        )
        result = ShardResult.model_validate_json(_call(request))
        _receipt_paths(cfg, shard, result)
        return result

    for wave in range(1, ledger.shards[-1].wave + 1):
        pending = [shard for shard in ledger.shards if shard.wave == wave and shard.state != "done"]
        if not pending:
            continue
        for shard in pending:
            shard.state, shard.error = "running", None
        _save(path, ledger)
        with ThreadPoolExecutor(max_workers=len(pending)) as pool:
            futures = {pool.submit(upload, shard): shard for shard in pending}
            for future in as_completed(futures):
                shard = futures[future]
                try:
                    shard.result = future.result()
                except (RunFatal, OSError, ValueError) as exc:
                    shard.state = "failed"
                    shard.error = (
                        str(exc) if isinstance(exc, RunFatal) else "invalid worker response"
                    )
                else:
                    shard.state = "done"
                _save(path, ledger)
        if any(shard.state == "failed" for shard in pending):
            break
    return ledger


def _merge(cfg: SnapshotConfig, ledger: Ledger) -> Ledger:
    """Record the intended final name before the remote move so a repeat can finish publication."""
    if ledger.merged:
        return ledger
    if any(shard.result is None or shard.state != "done" for shard in ledger.shards):
        raise RunFatal("shards are incomplete. Repeat distribute run before merging")
    results = []
    expected: set[str] = set()
    for shard in ledger.shards:
        assert shard.result is not None
        paths = _receipt_paths(cfg, shard, shard.result)
        if paths & expected:
            raise RunFatal("worker ledgers contain overlapping file paths")
        expected.update(paths)
        results.append(shard.result)
    rc = Rclone(cfg)
    if ledger.snapshot is None:
        now = utc_now()
        ts, _ = snapshot_timestamp(cfg, now)
        allocation = plan_upload(rc, ts, now, scope=ledger.id, archiving=False, allow_legacy=False)
        ledger.snapshot, ledger.created_at = allocation.snapshot_name, now
        _save(ledger_path(cfg), ledger)
    final, created = ledger.snapshot, ledger.created_at
    assert created is not None
    repos = [result.repo for result in results]
    warnings = list(dict.fromkeys(warning for result in results for warning in result.warnings))
    with TemporaryDirectory(prefix="repo-snapshot-merge-") as tmp:
        root = Path(tmp)
        write_snapshot_metadata(cfg, root, ManifestInput(final, created, repos, warnings=warnings))
        manifest_sha = sha256_text((root / "manifest.json").read_text("utf-8"))
        if rc.dir_exists(final):
            if (
                rc.dir_exists(ledger.target)
                or sha256_text(rc.cat(f"{final}/manifest.json")) != manifest_sha
            ):
                raise RunFatal("the planned snapshot name is already in use")
            finish_promotion(rc, final, final)
        else:
            entries = inventory(root)
            if rc.file_paths(ledger.target) - entries.keys() - {SYNC_MARKER} != expected:
                raise RunFatal("remote shard files do not match the completed worker ledgers")
            merge_cfg = _at_state(cfg, ledger_path(cfg).parent / ledger.id / "merge")
            progress = UploadProgress.load(merge_cfg.state_dir, final) or UploadProgress(
                snapshot_name=final,
                scope=ledger.id,
                remote_root=cfg.remote_root,
                created_at=created.isoformat(),
                target=ledger.target,
            )
            upload_batches(Rclone(merge_cfg), root, ledger.target, progress, entries, set(entries))
            finish_promotion(rc, ledger.target, final)
    promoted = PromoteResult(final, rc.path(final))
    _, when = snapshot_timestamp(cfg, created)
    publish_snapshot(
        rc,
        promoted,
        when,
        len(repos),
        totals(repos, include_tree=cfg.export.emit_browsable_tree)["total_bytes"],
        manifest_sha,
        archiving=cfg.retention.archive_previous_on_promote,
    )
    if promoted.warnings:
        raise RunFatal(
            "Snapshot moved. Publication remains incomplete.\n"
            f"{promoted.warnings[0]}\n"
            "Repeat distribute merge with the same config and overrides."
        )
    ledger.merged = True
    _save(ledger_path(cfg), ledger)
    return ledger


def _at_state(cfg: SnapshotConfig, path: Path) -> SnapshotConfig:
    return cfg.model_copy(
        update={"execution": cfg.execution.model_copy(update={"state_dir": str(path)})}
    )


def worker(task: WorkerTask) -> str:
    cfg = task.config
    if task.version != __version__ or task.worker not in cfg.distribute.workers:
        raise RunFatal("worker version or configuration does not match the coordinator")
    shard = task.shard
    if shard is None:
        found = discover_repos(cfg, only=task.repos, tier=task.tier)
        return json.dumps({repo.name: _origin_digest(repo.remote_url) for repo in found.repos})
    allowed = cfg.distribute.workers[task.worker].repos
    if (
        task.job is None
        or shard.worker != task.worker
        or (allowed and shard.repo not in allowed)
        or task.slots > cfg.remote.transfers
    ):
        raise RunFatal("invalid worker assignment")
    state = ledger_path(cfg).parent / task.job / task.worker / sha256_text(shard.repo)
    with FileLock(state / "shard.lock") as lock:
        if not lock.acquire():
            raise RunFatal("a previous attempt still holds the shard lock")
        receipt = state / "receipt.json"
        payload = state / "payload"
        if receipt.is_file():
            shutil.rmtree(payload, ignore_errors=True)
            return receipt.read_text("utf-8")
        cfg = _at_state(cfg, state)
        if not payload.is_dir():
            _stage(cfg, shard, payload)
        result = ShardResult.model_validate_json((payload / "repo.json").read_bytes())
        root = payload / "snapshot"
        entries = {
            path: entry
            for path, entry in inventory(root).items()
            if path.startswith(("repos/", "zips/"))
        }
        target = f".distributed-{task.job}"
        progress = UploadProgress.load(state, target) or UploadProgress(
            snapshot_name=target,
            scope=task.job,
            remote_root=cfg.remote_root,
            created_at=utc_now().isoformat(),
            target=target,
        )
        rc = Rclone(cfg, job_slots=task.slots)
        upload_batches(rc, root, target, progress, entries, set(entries))
        result.batches = progress.batches
        _receipt_paths(cfg, shard, result)
        _save(receipt, result)
        shutil.rmtree(payload, ignore_errors=True)
        return receipt.read_text("utf-8")


def _stage(cfg: SnapshotConfig, shard: Shard, payload: Path) -> None:
    """Publish the spool and its result together before uploading any batch."""
    with TemporaryDirectory(dir=payload.parent, prefix="staging-") as tmp:
        summary = snapshot_run(cfg, RunRequest(repos=[shard.repo], no_upload=True, output_dir=tmp))
        if summary.fatal_error or len(summary.repos) != 1 or not summary.repos[0].exported:
            raise RunFatal(f"could not export {shard.repo} on {shard.worker}")
        repo = summary.repos[0]
        if _origin_digest(repo.remote_url) != shard.origin:
            raise RunFatal(f"origin changed after planning {shard.repo}")
        spool = Path(tmp)
        _save(spool / "repo.json", ShardResult(repo=repo, warnings=summary.warnings))
        spool.replace(payload)
