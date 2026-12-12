"""``rclone`` wrapper and the atomic upload -> promote -> archive -> prune sequence.

Credentials live in rclone's own configuration. This module never reads that file and
never passes secrets on a command line; every remote path is built from configured names.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from threading import Event

from ._foundation import CmdResult, Redactor, RunFatal, get_logger, run_cmd_sync, trace
from .config import SnapshotConfig
from .manifest import render_latest_pointer, sha256_text
from .retention import GIB, RetentionResult, apply_retention, snapshot_regex
from .upload import UploadProgress, inventory, upload_batches, upload_journals

log = get_logger("remote")
_AUTH = re.compile(
    r"invalid_grant|token.{0,40}(expired|revoked)|oauth2|couldn't login|refresh token|"
    r"unauthori[sz]ed|\b401\b|invalid_client",
    re.IGNORECASE,
)
STALE_STAGING_AGE = timedelta(hours=24)
SYNC_MARKER = ".sync-incomplete"
LEGACY_MARKER_TEXT = "update in progress"
BATCH_MARKER_TEXT = "batch upload in progress"


class RemoteError(RunFatal):
    """An rclone failure; ``auth`` is set when it looks like an expired or revoked login."""

    def __init__(self, message: str, *, auth: bool = False, code: int = 1, timed_out: bool = False):
        super().__init__(message)
        self.auth = auth
        self.code = code
        self.timed_out = timed_out


class Rclone:
    def __init__(self, cfg: SnapshotConfig, binary: str = "rclone", *, job_slots: int = 1):
        self.cfg = cfg
        self.binary = binary
        self.job_slots = job_slots
        self.batch_slots = (
            min(cfg.remote.batch_parallelism, cfg.remote.transfers) if job_slots == 1 else 1
        )
        self._redact = Redactor()

    def path(self, sub: str = "") -> str:
        base = f"{self.cfg.remote.remote_name}:{self.cfg.remote.root_path}"
        return f"{base}/{sub}".rstrip("/") if sub else base

    def _tuning(self, *, batch: bool = False) -> list[str]:
        r = self.cfg.remote
        args = [
            "--retries",
            str(1 if batch else r.retries),
            "--low-level-retries",
            str(r.low_level_retries),
            "-v",
            "--stats",
            "10m",
            "--stats-one-line",
        ]
        if r.bwlimit:
            args += ["--bwlimit", r.bwlimit]
        return args

    def run(
        self,
        *args: str,
        timeout: float = 300,
        input_bytes: bytes | None = None,
        batch: bool = False,
    ) -> CmdResult:
        trace(log, "rclone", cmd=args[0], argc=len(args))
        r = self.cfg.remote
        slots = self.job_slots * (self.batch_slots if batch else 1)
        budget = [
            "--transfers",
            str(r.transfers // slots),
            "--checkers",
            str(max(1, r.checkers // slots)),
            "--tpslimit",
            str(r.tpslimit / slots),
        ]
        res = run_cmd_sync([self.binary, *args, *budget], timeout=timeout, input_bytes=input_bytes)
        if res.ok:
            return res
        err = self._redact(res.err)
        if len(err) > 400:
            err = f"{err[:120]} ... {err[-280:]}"
        if res.returncode == 127:
            raise RemoteError(f"rclone is not installed or not executable: {err}", code=127)
        auth = bool(_AUTH.search(res.err))
        hint = (
            f" (authentication problem: re-authorize with `rclone config reconnect "
            f"{self.cfg.remote.remote_name}:`)"
            if auth
            else ""
        )
        raise RemoteError(
            f"rclone {args[0]} failed (exit {res.returncode}): {err}{hint}",
            auth=auth,
            code=res.returncode,
            timed_out=res.timed_out,
        )

    # -- read-only ---------------------------------------------------------
    def probe_root(self) -> None:
        self.run("lsd", self.path(), "--max-depth", "1", timeout=120)

    def about(self) -> dict:
        res = self.run("about", f"{self.cfg.remote.remote_name}:", "--json", timeout=120)
        return json.loads(res.out or "{}")

    def free_gib(self) -> float | None:
        try:
            free = self.about().get("free")
        except (RemoteError, json.JSONDecodeError):
            return None
        return None if free is None else free / GIB

    def lsf(
        self,
        sub: str,
        *,
        dirs_only: bool = False,
        files_only: bool = False,
        recursive: bool = False,
    ) -> list[str]:
        args = ["lsf", self.path(sub)]
        if dirs_only:
            args.append("--dirs-only")
        if files_only:
            args.append("--files-only")
        if recursive:
            args.append("-R")
        res = self.run(*args)
        return [ln.rstrip("/") if dirs_only else ln for ln in res.out.splitlines() if ln]

    def dir_exists(self, sub: str) -> bool:
        try:
            self.run("lsf", self.path(sub), "--max-depth", "1")
        except RemoteError as exc:
            if exc.code == 3 and not exc.auth:
                return False
            raise
        return True

    def cat(self, sub: str) -> str:
        return self.run("cat", self.path(sub)).stdout.decode("utf-8", "replace")

    # -- mutating ----------------------------------------------------------
    def copy_batch(self, local: Path, sub: str, files: list[str], *, timeout: float) -> None:
        if len(files) == 1 and ("\n" in files[0] or "\r" in files[0]):
            args = ("copyto", str(local / files[0]), self.path(f"{sub}/{files[0]}"))
            paths = None
        else:
            args = ("copy", str(local), self.path(sub), "--no-traverse", "--files-from-raw", "-")
            paths = ("\n".join(files) + "\n").encode("utf-8")
        self.run(
            *args,
            "--checksum",
            *self._tuning(batch=True),
            timeout=timeout,
            input_bytes=paths,
            batch=True,
        )

    def batch_present(self, sub: str, files: list[str], size: int, *, timeout: float) -> bool:
        if len(files) == 1 and ("\n" in files[0] or "\r" in files[0]):
            args = (self.path(f"{sub}/{files[0]}"), "--stat")
            paths = None
            command = "lsjson"
        else:
            args = (self.path(sub), "--json", "--no-traverse", "--files-from-raw", "-")
            paths = ("\n".join(files) + "\n").encode("utf-8")
            command = "size"
        try:
            res = self.run(command, *args, timeout=timeout, input_bytes=paths, batch=True)
        except RemoteError as exc:
            if exc.code in (3, 4) and not exc.auth:
                return False
            raise
        try:
            doc = json.loads(res.out)
            if command == "lsjson":
                return doc is not None and not doc["IsDir"] and doc["Size"] == size
            return (doc["count"], doc["bytes"]) == (len(files), size)
        except (ValueError, TypeError, KeyError) as exc:
            raise RemoteError("rclone returned invalid size results for an upload batch") from exc

    def file_paths(self, sub: str) -> set[str]:
        res = self.run(
            "lsjson",
            self.path(sub),
            "--recursive",
            "--files-only",
            timeout=self.cfg.remote.upload_timeout_seconds,
        )
        return {row["Path"] for row in json.loads(res.out)}

    def copy_within(self, src_sub: str, dst_sub: str, includes: list[str]) -> None:
        filters = [arg for pat in includes for arg in ("--include", pat)]
        self.run(
            "copy",
            self.path(src_sub),
            self.path(dst_sub),
            *filters,
            *self._tuning(),
            timeout=self.cfg.remote.upload_timeout_seconds,
        )

    def size(self, sub: str, includes: list[str]) -> tuple[int, int]:
        filters = [arg for pat in includes for arg in ("--include", pat)]
        res = self.run("size", self.path(sub), "--json", *filters, timeout=600)
        doc = json.loads(res.out or "{}")
        return int(doc.get("count", 0)), int(doc.get("bytes", 0))

    def delete_file(self, sub: str) -> None:
        self.run("deletefile", self.path(sub))

    def mkdir(self, sub: str) -> None:
        self.run("mkdir", self.path(sub))

    def moveto(self, src_sub: str, dst_sub: str) -> None:
        self.run("moveto", self.path(src_sub), self.path(dst_sub))

    def purge(self, sub: str) -> None:
        self.run("purge", self.path(sub))

    def write_text(self, sub: str, text: str) -> None:
        self.run("rcat", self.path(sub), input_bytes=text.encode("utf-8"))

    def write_text_if_changed(self, sub: str, text: str) -> None:
        try:
            if self.cat(sub) == text:
                return
        except RemoteError as exc:
            if exc.auth or exc.code not in (3, 4):
                raise
        self.write_text(sub, text)


@dataclass
class PromoteResult:
    snapshot_name: str
    remote_path: str
    moved_to_archive: list[str] = field(default_factory=list)
    retention: RetentionResult = field(default_factory=RetentionResult)
    remote_free_gib: float | None = None
    warnings: list[str] = field(default_factory=list)
    promotion: str = "stage-and-move"

    @property
    def housekeeping_failed(self) -> bool:
        return bool(self.warnings)


def completed_snapshots(rc: Rclone) -> list[str]:
    pattern = snapshot_regex(rc.cfg.remote.snapshot_prefix)
    reserved = _reserved_names(rc, upload_journals(rc.cfg.state_dir))
    return sorted(
        name
        for name in rc.lsf("", dirs_only=True)
        if name not in reserved
        and pattern.match(name)
        and SYNC_MARKER not in rc.lsf(name, files_only=True)
    )


def _reserved_names(rc: Rclone, journals: list[UploadProgress]) -> set[str]:
    return {
        name
        for upload in journals
        if upload.remote_root == rc.cfg.remote_root and not upload.complete
        for name in (upload.snapshot_name, upload.base)
        if name is not None
    }


def plan_upload(
    rc: Rclone, ts: str, created: datetime, *, scope: str, archiving: bool, allow_legacy: bool
) -> UploadProgress:
    cfg = rc.cfg
    journals = upload_journals(cfg.state_dir)
    for saved in journals:
        if saved.scope == scope and not saved.complete:
            return saved

    prefix = cfg.remote.snapshot_prefix
    pattern = snapshot_regex(prefix)
    folders = set(rc.lsf("", dirs_only=True))
    previous = []
    known = {entry.snapshot_name for entry in journals}
    known.update(path.stem for path in (cfg.state_dir / "uploads" / "completed").glob("*.json"))
    reserved = _reserved_names(rc, journals)
    if archiving:
        for name in sorted(folders, reverse=True):
            if name in reserved or not pattern.match(name):
                continue
            markers = set(rc.lsf(name, files_only=True))
            if SYNC_MARKER in markers:
                if (
                    allow_legacy
                    and not previous
                    and name not in known
                    and cfg.retention.managed_marker in markers
                    and rc.cat(f"{name}/{SYNC_MARKER}").strip() == LEGACY_MARKER_TEXT
                ):
                    return UploadProgress(
                        snapshot_name=name,
                        scope=scope,
                        remote_root=cfg.remote_root,
                        created_at=created.isoformat(),
                        target=name,
                    )
            else:
                previous.append(name)

    name = prefix + ts
    local_ts = datetime.strptime(ts, "%Y%m%d-%H%M%S")
    while {name, f".staging-{name}"} & (folders | known | reserved):
        local_ts += timedelta(seconds=1)
        name = f"{prefix}{local_ts:%Y%m%d-%H%M%S}"
    base = previous[0] if previous else None
    return UploadProgress(
        snapshot_name=name,
        scope=scope,
        remote_root=cfg.remote_root,
        created_at=created.isoformat(),
        target=name if base else f".staging-{name}",
        base=base,
    )


def promote_and_archive(
    rc: Rclone,
    cfg: SnapshotConfig,
    snapshot_dir: Path,
    ts: str,
    created: datetime,
    *,
    expected_files: list[str],
    repo_count: int,
    total_bytes: int,
    archive_previous: bool = True,
    progress: UploadProgress | None = None,
    stop: Event | None = None,
) -> PromoteResult:
    """Make ``snapshot_dir`` the live snapshot, then housekeep.

    With a previous live snapshot to archive, the previous folder is renamed to the new
    dated name and batches copy into it in place, so only changed files upload.
    Otherwise, batches copy to a staging folder and it moves into place.
    Upload, verification and promotion failures
    raise ``RemoteError`` (run-fatal); failures after promotion (archiving, pointer, staging
    sweep, retention) are returned as warnings because the new snapshot is already live.
    """
    r, ret = cfg.remote, cfg.retention
    archiving = archive_previous and ret.archive_previous_on_promote
    required = {ret.managed_marker, "MANIFEST.md", "manifest.json", *expected_files}
    entries = inventory(snapshot_dir)
    absent = sorted(required - entries.keys())
    if absent:
        raise RemoteError(
            f"the local snapshot is missing {len(absent)} file(s) ({', '.join(absent[:5])}); "
            "nothing on the drive was changed"
        )
    if progress is None:
        progress = plan_upload(
            rc, ts, created, scope=cfg.remote_root, archiving=archiving, allow_legacy=True
        )

    final = progress.snapshot_name
    result = PromoteResult(final, f"{r.remote_name}:{r.root_path}/{final}")
    target = progress.target
    final_exists = rc.dir_exists(final)
    if target == final:
        result.promotion = "rename-and-sync"
    # Write the destination intent before archiving or moving anything. If the process
    # dies between rename and checkpoint, the same journal still names both folders.
    progress.save(cfg.state_dir)
    if progress.base and not final_exists:
        _rename_previous(rc, cfg, progress.base, final, result)
    target = final if final_exists else target
    try:
        exists = rc.dir_exists(target)
        if not exists or SYNC_MARKER not in rc.lsf(target, files_only=True):
            rc.write_text(f"{target}/{SYNC_MARKER}", BATCH_MARKER_TEXT + "\n")
        paths_digest = sha256_text(json.dumps(sorted(entries)))
        if progress.reconciled_paths != paths_digest:
            if exists:
                _purge_absent_subtrees(rc, snapshot_dir, target)
                for path in sorted(rc.file_paths(target) - entries.keys() - {SYNC_MARKER}):
                    if PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts:
                        raise RemoteError("rclone returned an invalid path during reconciliation")
                    rc.delete_file(f"{target}/{path}")
            # If interrupted, repeat reconciliation while the marker still guards the folder.
            progress.reconciled_paths = paths_digest
            progress.save(cfg.state_dir)
        if rc.batch_slots > 1:
            # Separate rclone processes must not race to create a common directory.
            remote_dirs = set(rc.lsf(target, dirs_only=True))
            for top in ("repos", "zips"):
                if (snapshot_dir / top).is_dir() and top not in remote_dirs:
                    rc.mkdir(f"{target}/{top}")
        upload_batches(rc, snapshot_dir, target, progress, entries, required, stop)
        if stop is not None and stop.is_set():
            raise RemoteError("upload interrupted")
        finish_promotion(rc, target, final)
        progress.complete = True
        progress.save(cfg.state_dir)
    except RemoteError as exc:
        raise RemoteError(
            f"{exc}; {final} is incomplete. Repeat the same run to resume from its checkpoint.",
            auth=exc.auth,
            code=exc.code,
            timed_out=exc.timed_out,
        ) from exc
    publish_snapshot(
        rc,
        result,
        created,
        repo_count,
        total_bytes,
        sha256_text((snapshot_dir / "manifest.json").read_text("utf-8")),
        archiving=archiving,
    )
    return result


def finish_promotion(rc: Rclone, target: str, final: str) -> None:
    if target != final:
        rc.moveto(target, final)
    if SYNC_MARKER in rc.lsf(final, files_only=True):
        rc.delete_file(f"{final}/{SYNC_MARKER}")


def publish_snapshot(
    rc: Rclone,
    result: PromoteResult,
    created: datetime,
    repo_count: int,
    total_bytes: int,
    manifest_sha: str,
    *,
    archiving: bool,
) -> None:
    cfg = rc.cfg
    r, ret = cfg.remote, cfg.retention
    final = result.snapshot_name
    log.info("snapshot_promoted", snapshot=final, promotion=result.promotion)

    if r.write_latest_pointer:
        try:
            rc.write_text_if_changed(
                r.latest_pointer_filename,
                render_latest_pointer(final, created, repo_count, manifest_sha),
            )
        except (RunFatal, OSError) as exc:
            result.warnings.append(f"updating {r.latest_pointer_filename} failed: {exc}")
            return

    if archiving:
        try:
            for name in completed_snapshots(rc):
                if name == final:
                    continue
                if name not in result.moved_to_archive and rc.dir_exists(name):
                    rc.moveto(name, f"{r.archive_subpath}/{name}")
                    result.moved_to_archive.append(name)
        except RunFatal as exc:
            result.warnings.append(f"archiving previous snapshots failed: {exc}")

    try:
        _sweep_stale_staging(rc, cfg, created)
    except RunFatal as exc:
        result.warnings.append(f"stale staging sweep failed: {exc}")

    result.remote_free_gib = rc.free_gib()
    if ret.enabled:
        try:
            result.retention = apply_retention(
                rc,
                r,
                ret,
                active_count=1,
                active_bytes=total_bytes,
                remote_free_gib=result.remote_free_gib,
            )
            result.warnings += result.retention.errors
        except RunFatal as exc:
            result.warnings.append(f"retention failed: {exc}")


def _archive_filters(cfg: SnapshotConfig) -> list[str]:
    """What the archive keeps of a superseded snapshot: manifests plus the full-content zips.

    Each zip holds a repo's whole export, so the browsable tree is dropped; with zips
    disabled the tree is the only content and is kept instead.
    """
    keep = [f"/{cfg.retention.managed_marker}", "/MANIFEST.md", "/manifest.json"]
    return keep + (["/zips/**"] if cfg.export.emit_zips else ["/repos/**"])


def _rename_previous(
    rc: Rclone, cfg: SnapshotConfig, base: str, final: str, result: PromoteResult
) -> None:
    """Archive ``base``, flag it as mid-update, then rename it to ``final``.

    A folder still carrying ``SYNC_MARKER`` is a half-updated copy of a snapshot an earlier
    run already archived, so it is renamed again without being archived a second time.
    """
    r = cfg.remote
    if SYNC_MARKER not in rc.lsf(base, files_only=True):
        keep = _archive_filters(cfg)
        target = f"{r.archive_subpath}/{base}"
        rc.copy_within(base, target, keep)
        want, got = rc.size(base, keep), rc.size(target, keep)
        if want != got:
            raise RemoteError(
                f"archive copy of {base} did not verify (source {want[0]} file(s) / {want[1]} "
                f"bytes, archive {got[0]} / {got[1]}); the live snapshot is untouched"
            )
        rc.write_text(f"{base}/{SYNC_MARKER}", BATCH_MARKER_TEXT + "\n")
        result.moved_to_archive.append(base)
    rc.moveto(base, final)


def _purge_absent_subtrees(rc: Rclone, snapshot_dir: Path, final: str) -> None:
    """Purge each remote folder, one level or two below ``final``, that the local tree lacks.

    ``rclone sync`` removes extra files one object at a time. On Google Drive that ran at
    about 1.6 objects a second, so a repo that left the snapshot (thousands of objects)
    outlasted the run's time limit. A folder purge is one call per folder.
    """
    local_top = {p.name for p in snapshot_dir.iterdir() if p.is_dir()}
    for top in rc.lsf(final, dirs_only=True):
        if top not in local_top:
            rc.purge(f"{final}/{top}")
            continue
        local_children = {p.name for p in (snapshot_dir / top).iterdir() if p.is_dir()}
        for child in rc.lsf(f"{final}/{top}", dirs_only=True):
            if child not in local_children:
                rc.purge(f"{final}/{top}/{child}")


def _sweep_stale_staging(rc: Rclone, cfg: SnapshotConfig, now: datetime) -> None:
    from .retention import parse_snapshot_time

    prefix = f".staging-{cfg.remote.snapshot_prefix}"
    for name in rc.lsf("", dirs_only=True):
        if not name.startswith(prefix):
            continue
        when = parse_snapshot_time(name[len(".staging-") :], cfg.remote.snapshot_prefix)
        if (
            when is not None
            and now.replace(tzinfo=None) - when > STALE_STAGING_AGE
            and not rc.lsf(name)
        ):
            rc.purge(name)
