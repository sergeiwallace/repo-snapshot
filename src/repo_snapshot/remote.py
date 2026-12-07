"""``rclone`` wrapper and the atomic upload -> promote -> archive -> prune sequence.

Credentials live in rclone's own configuration. This module never reads that file and
never passes secrets on a command line; every remote path is built from configured names.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from ._foundation import CmdResult, Redactor, RunFatal, get_logger, run_cmd_sync, trace
from .config import SnapshotConfig
from .manifest import render_latest_pointer, sha256_text
from .retention import GIB, RetentionResult, apply_retention, snapshot_regex

log = get_logger("remote")
_AUTH = re.compile(
    r"invalid_grant|token.{0,40}(expired|revoked)|oauth2|couldn't login|refresh token|"
    r"unauthori[sz]ed|\b401\b|invalid_client",
    re.IGNORECASE,
)
STALE_STAGING_AGE = timedelta(hours=24)
SYNC_MARKER = ".sync-incomplete"


class RemoteError(RunFatal):
    """An rclone failure; ``auth`` is set when it looks like an expired or revoked login."""

    def __init__(self, message: str, *, auth: bool = False, code: int = 1):
        super().__init__(message)
        self.auth = auth
        self.code = code


class Rclone:
    def __init__(self, cfg: SnapshotConfig, binary: str = "rclone"):
        self.cfg = cfg
        self.binary = binary
        self._redact = Redactor()

    def path(self, sub: str = "") -> str:
        base = f"{self.cfg.remote.remote_name}:{self.cfg.remote.root_path}"
        return f"{base}/{sub}".rstrip("/") if sub else base

    def _tuning(self) -> list[str]:
        r = self.cfg.remote
        args = [
            "--transfers",
            str(r.transfers),
            "--checkers",
            str(r.checkers),
            "--tpslimit",
            f"{r.tpslimit:g}",
            "--retries",
            str(r.retries),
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

    def run(self, *args: str, timeout: float = 300, input_bytes: bytes | None = None) -> CmdResult:
        trace(log, "rclone", cmd=args[0], argc=len(args))
        res = run_cmd_sync([self.binary, *args], timeout=timeout, input_bytes=input_bytes)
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
    def copy_up(self, local: Path, sub: str) -> None:
        self.run(
            "copy",
            str(local),
            self.path(sub),
            *self._tuning(),
            timeout=self.cfg.remote.upload_timeout_seconds,
        )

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

    def sync_up(self, local: Path, sub: str, *, protect: list[str]) -> None:
        """Make ``sub`` match ``local``, sending only files whose content differs.

        ``--checksum`` is what makes an unchanged repo skip: its zip is byte-identical
        from day to day but carries a fresh modification time.
        """
        self.run(
            "sync",
            str(local),
            self.path(sub),
            "--checksum",
            *[arg for pat in protect for arg in ("--exclude", pat)],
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

    def moveto(self, src_sub: str, dst_sub: str) -> None:
        self.run("moveto", self.path(src_sub), self.path(dst_sub))

    def purge(self, sub: str) -> None:
        self.run("purge", self.path(sub))

    def write_text(self, sub: str, text: str) -> None:
        self.run("rcat", self.path(sub), input_bytes=text.encode("utf-8"))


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
) -> PromoteResult:
    """Make ``snapshot_dir`` the live snapshot, then housekeep.

    With a previous live snapshot to archive, the previous folder is renamed to the new
    dated name and the staged tree is synced into it in place, so only changed files
    upload (``rename-and-sync``). Otherwise the tree is uploaded whole to a staging folder
    and moved into place (``stage-and-move``). Upload, verification and promotion failures
    raise ``RemoteError`` (run-fatal); failures after promotion (archiving, pointer, staging
    sweep, retention) are returned as warnings because the new snapshot is already live.
    """
    r, ret = cfg.remote, cfg.retention
    final = f"{r.snapshot_prefix}{ts}"
    pattern = snapshot_regex(r.snapshot_prefix)
    archiving = archive_previous and ret.archive_previous_on_promote
    previous = sorted(n for n in rc.lsf("", dirs_only=True) if pattern.match(n) and n != final)
    resuming = rc.dir_exists(final)
    required = {ret.managed_marker, "MANIFEST.md", "manifest.json", *expected_files}

    result = PromoteResult(final, f"{r.remote_name}:{r.root_path}/{final}")
    if resuming or (archiving and previous):
        result.promotion = "rename-and-sync"
        absent = sorted(f for f in required if not (snapshot_dir / f).is_file())
        if absent:
            raise RemoteError(
                f"the local snapshot is missing {len(absent)} file(s) ({', '.join(absent[:5])}); "
                "nothing on the drive was changed"
            )
        base = None if resuming else previous[-1]
        if base is not None:
            _rename_previous(rc, cfg, base, final, result)
        _sync_into_place(rc, snapshot_dir, final, required)
    else:
        staging = f".staging-{final}"
        rc.copy_up(snapshot_dir, staging)
        _require_present(rc, staging, required, "remote staging verification")
        rc.moveto(staging, final)
    log.info("snapshot_promoted", snapshot=final, promotion=result.promotion)

    if archiving:
        try:
            for name in previous:
                if name not in result.moved_to_archive and rc.dir_exists(name):
                    rc.moveto(name, f"{r.archive_subpath}/{name}")
                    result.moved_to_archive.append(name)
        except RunFatal as exc:
            result.warnings.append(f"archiving previous snapshots failed: {exc}")

    if r.write_latest_pointer:
        try:
            manifest_sha = sha256_text((snapshot_dir / "manifest.json").read_text("utf-8"))
            rc.write_text(
                r.latest_pointer_filename,
                render_latest_pointer(final, created, repo_count, manifest_sha),
            )
        except (RunFatal, OSError) as exc:
            result.warnings.append(f"updating {r.latest_pointer_filename} failed: {exc}")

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
    return result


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
        rc.write_text(f"{base}/{SYNC_MARKER}", "update in progress\n")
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


def _sync_into_place(rc: Rclone, snapshot_dir: Path, final: str, required: set[str]) -> None:
    try:
        _purge_absent_subtrees(rc, snapshot_dir, final)
        rc.sync_up(snapshot_dir, final, protect=[f"/{SYNC_MARKER}"])
        _require_present(rc, final, required, "remote verification after sync")
        if SYNC_MARKER in rc.lsf(final, files_only=True):
            rc.delete_file(f"{final}/{SYNC_MARKER}")
    except RemoteError as exc:
        raise RemoteError(
            f"{exc}; {final} holds a partly updated snapshot and is flagged with {SYNC_MARKER}: "
            "the next run resumes the sync into the same folder and never deletes it",
            auth=exc.auth,
            code=exc.code,
        ) from exc


def _require_present(rc: Rclone, sub: str, required: set[str], what: str) -> None:
    missing = sorted(required - set(rc.lsf(sub, files_only=True, recursive=True)))
    if missing:
        raise RemoteError(
            f"{what} failed; missing {len(missing)} file(s): " + ", ".join(missing[:5])
        )


def _sweep_stale_staging(rc: Rclone, cfg: SnapshotConfig, now: datetime) -> None:
    from .retention import parse_snapshot_time

    prefix = f".staging-{cfg.remote.snapshot_prefix}"
    for name in rc.lsf("", dirs_only=True):
        if not name.startswith(prefix):
            continue
        when = parse_snapshot_time(name[len(".staging-") :], cfg.remote.snapshot_prefix)
        if when is not None and now.replace(tzinfo=None) - when > STALE_STAGING_AGE:
            rc.purge(name)
