"""Clean per-repo export: ``git archive`` -> filtered browsable tree + deterministic zip."""

from __future__ import annotations

import asyncio
import hashlib
import posixpath
import shutil
import tarfile
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from ._foundation import get_logger, trace
from .config import SnapshotConfig, matches_any, path_glob_regex
from .discovery import RepoCandidate
from .secrets import BLOCKED, ERROR, SCRUBBED, ScanResult, scan_staged_repo, scrub_staged_repo
from .sync import AHEAD_LOCAL, SyncResult, git

EXPORTED = "EXPORTED"
FAILED = "FAILED"
PLANNED = "PLANNED"
BLOCKED_SECRET = "BLOCKED_SECRET"
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
log = get_logger("export")


class ExportError(Exception):
    """A recoverable per-repo export failure."""


@dataclass
class ExportOutcome:
    status: str
    ref_label: str = ""
    commit_sha: str = ""
    commit_date: str = ""
    latest_subject: str = ""
    files: int = 0
    excluded_files: int = 0
    raw_bytes: int = 0
    zip_bytes: int = 0
    zip_sha256: str | None = None
    error: str | None = None
    scan: ScanResult | None = None
    exclude_globs: list[str] = field(default_factory=list)


def exclusion_patterns(cfg: SnapshotConfig, repo: str):
    globs = [
        *cfg.export.exclude_paths,
        *cfg.export.repo_exclude_paths.get(repo, []),
        *cfg.secret_scan.exclude_paths,
        *cfg.secret_scan.repo_exclude_paths.get(repo, []),
    ]
    return {g: path_glob_regex(g) for g in globs}


def safe_relpath(name: str) -> str | None:
    """Normalise an archive member name; ``None`` if it is absolute or escapes the root."""
    norm = posixpath.normpath(name.replace("\\", "/"))
    if (
        norm in (".", "")
        or norm.startswith(("/", "../"))
        or norm == ".."
        or ":" in norm.split("/")[0]
    ):
        return None
    return norm


async def select_ref(repo: RepoCandidate, sync: SyncResult, cfg: SnapshotConfig) -> tuple[str, str]:
    """Pick the ref to export; returns ``(commit-ish, label)`` or raises ``ExportError``."""
    remote = cfg.sync.remote
    default = sync.default_branch
    policy = cfg.export.ref_policy
    head_label = f"HEAD ({default or 'detached'})"
    if policy == "head_only" or (policy == "remote_or_ahead_local" and sync.status == AHEAD_LOCAL):
        return "HEAD", head_label
    remote_ref = f"{remote}/{default}" if default else None
    if (
        remote_ref
        and (
            await git(repo.path, "show-ref", "--verify", "--quiet", f"refs/remotes/{remote_ref}")
        ).ok
    ):
        return f"refs/remotes/{remote_ref}", remote_ref
    if policy == "remote_only":
        raise ExportError(f"no remote-tracking ref for the default branch ({remote_ref})")
    if (
        default
        and (await git(repo.path, "show-ref", "--verify", "--quiet", f"refs/heads/{default}")).ok
    ):
        return f"refs/heads/{default}", default
    return "HEAD", head_label


async def _resolve(repo: RepoCandidate, ref: str) -> tuple[str, str, str]:
    sha = await git(repo.path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if not sha.ok:
        raise ExportError(f"cannot resolve {ref}")
    info = await git(repo.path, "log", "-1", "--format=%cs%x00%s", sha.out)
    date, _, subject = info.out.partition("\x00")
    return sha.out, date, subject.strip()


async def plan_export(repo: RepoCandidate, sync: SyncResult, cfg: SnapshotConfig) -> ExportOutcome:
    """Dry-run: resolve the ref and count what would be exported, writing nothing."""
    try:
        ref, label = await select_ref(repo, sync, cfg)
        sha, date, subject = await _resolve(repo, ref)
        listing = await git(repo.path, "ls-tree", "-r", "--name-only", "-z", sha, timeout=120)
        if not listing.ok:
            raise ExportError(f"git ls-tree failed: {listing.err[:200]}")
    except ExportError as exc:
        return ExportOutcome(FAILED, error=str(exc))
    pats = list(exclusion_patterns(cfg, repo.name).values())
    names = [n for n in listing.out.split("\x00") if n]
    kept = [n for n in names if not matches_any(pats, n)]
    return ExportOutcome(PLANNED, label, sha, date, subject, len(kept), len(names) - len(kept))


def _materialize(
    tar_path: Path, tree: Path, pats, cancel: threading.Event
) -> tuple[int, int, int, set[str]]:
    files = excluded = raw = 0
    matched_globs: set[str] = set()
    with tarfile.open(tar_path, "r:") as tf:
        for member in tf:
            if cancel.is_set():
                raise ExportError("export cancelled (timeout)")
            if member.isdir():
                continue
            rel = safe_relpath(member.name)
            if not member.isfile() or rel is None:
                excluded += 1
                continue
            hits = {glob for glob, pattern in pats.items() if pattern.fullmatch(rel)}
            if hits:
                matched_globs.update(hits)
                excluded += 1
                continue
            dest = tree / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                excluded += 1
                continue
            with src, dest.open("wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
            dest.chmod(0o755 if member.mode & 0o111 else 0o644)
            files += 1
            raw += member.size
    return files, excluded, raw, matched_globs


def _write_zip(tree: Path, zip_path: Path) -> tuple[int, str]:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    rels = sorted(p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file())
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in rels:
            path = tree / rel
            info = zipfile.ZipInfo(rel, _ZIP_EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = ((path.stat().st_mode & 0o777) | 0o100000) << 16
            with path.open("rb") as src, zf.open(info, "w") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
    digest = hashlib.sha256()
    with zip_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return zip_path.stat().st_size, digest.hexdigest()


def discard_repo_output(snapshot_dir: Path, repo: str) -> None:
    """Remove one repo's staged zip and browsable tree (never anything else)."""
    shutil.rmtree(snapshot_dir / "repos" / repo, ignore_errors=True)
    zip_path = snapshot_dir / "zips" / f"{repo}.zip"
    zip_path.unlink(missing_ok=True)


async def export_repo(
    repo: RepoCandidate,
    sync: SyncResult,
    cfg: SnapshotConfig,
    staging: Path,
    *,
    nice: int = 0,
    scanner_path: str | None = None,
) -> ExportOutcome:
    """Export ``repo`` into ``staging/snapshot/{zips,repos}``; stage nothing on failure.

    Only committed Git content is read (``git archive``), so untracked scratch files,
    ``.venv/`` and other working-tree state can never reach the output.
    """
    snap = staging / "snapshot"
    work = staging / "work" / repo.name
    tree = work / "tree"
    try:
        ref, label = await select_ref(repo, sync, cfg)
        sha, date, subject = await _resolve(repo, ref)
        work.mkdir(parents=True, exist_ok=True)
        tar_path = work / "export.tar"
        res = await git(
            repo.path,
            "archive",
            "--format=tar",
            f"--output={tar_path}",
            sha,
            timeout=cfg.export.timeout_seconds,
            nice=nice,
        )
        if not res.ok:
            raise ExportError(
                "git archive timed out" if res.timed_out else f"git archive failed: {res.err[:200]}"
            )
        cancel = threading.Event()
        task = asyncio.ensure_future(
            asyncio.to_thread(
                _materialize, tar_path, tree, exclusion_patterns(cfg, repo.name), cancel
            )
        )
        try:
            files, excluded, raw, matched_globs = await asyncio.wait_for(
                asyncio.shield(task), timeout=cfg.export.timeout_seconds
            )
        except TimeoutError as exc:
            cancel.set()
            await asyncio.gather(task, return_exceptions=True)
            raise ExportError("export timed out") from exc
        tar_path.unlink(missing_ok=True)

        scan = await scan_staged_repo(
            tree, None, cfg.secret_scan, scanner_path=scanner_path, nice=nice, repo=repo.name
        )
        if scan.status == BLOCKED and cfg.secret_scan.on_finding == "scrub":
            scan = await scrub_staged_repo(
                tree, scan, cfg.secret_scan, scanner_path=scanner_path, nice=nice, repo=repo.name
            )
            if scan.status == SCRUBBED:
                files -= scan.dropped_files
                excluded += scan.dropped_files
                raw += scan.bytes_delta
        if scan.status in (BLOCKED, ERROR):
            status = BLOCKED_SECRET if scan.status == BLOCKED else FAILED
            return ExportOutcome(status, label, sha, date, subject, error=scan.summary(), scan=scan)

        zip_bytes, zip_sha = 0, None
        if cfg.export.emit_zips:
            zip_bytes, zip_sha = await asyncio.to_thread(
                _write_zip, tree, snap / "zips" / f"{repo.name}.zip"
            )
        if cfg.export.emit_browsable_tree:
            dest = snap / "repos" / repo.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(tree), str(dest))
        trace(log, "exported", repo=repo.name, files=files, excluded=excluded, sha=sha)
        export_globs = {
            *cfg.export.exclude_paths,
            *cfg.export.repo_exclude_paths.get(repo.name, []),
        }
        return ExportOutcome(
            EXPORTED,
            label,
            sha,
            date,
            subject,
            files,
            excluded,
            raw,
            zip_bytes,
            zip_sha,
            scan=scan,
            exclude_globs=sorted(export_globs & matched_globs),
        )
    except ExportError as exc:
        discard_repo_output(snap, repo.name)
        return ExportOutcome(FAILED, error=str(exc))
    except Exception as exc:  # worker boundary: one repo never aborts the run
        discard_repo_output(snap, repo.name)
        return ExportOutcome(FAILED, error=f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
