"""Safe per-repo Git sync: fetch, then fast-forward a clean default branch only.

The module never runs any command that discards or rewrites local work: it contains no
reset, checkout-of-paths, clean, stash, rebase, commit or push invocation. A tree that
cannot be fast-forwarded safely is classified and left byte-identical.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ._foundation import CmdResult, get_logger, run_cmd, trace, try_lock, unlock
from .config import SnapshotConfig

UP_TO_DATE = "UP_TO_DATE"
FAST_FORWARDED = "FAST_FORWARDED"
AHEAD_LOCAL = "AHEAD_LOCAL"
BEHIND = "BEHIND"
SKIPPED = "SKIPPED"
NEEDS_HUMAN_DIRTY = "NEEDS_HUMAN_DIRTY"
NEEDS_HUMAN_DIVERGED = "NEEDS_HUMAN_DIVERGED"
NEEDS_HUMAN_NON_DEFAULT_BRANCH = "NEEDS_HUMAN_NON_DEFAULT_BRANCH"
LOCKED = "LOCKED"
SYNC_ERROR = "SYNC_ERROR"
NO_REMOTE = "NO_REMOTE"

NEEDS_ATTENTION = {
    NEEDS_HUMAN_DIRTY,
    NEEDS_HUMAN_DIVERGED,
    NEEDS_HUMAN_NON_DEFAULT_BRANCH,
    LOCKED,
    SYNC_ERROR,
}
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}

SyncMode = Literal["full", "classify"]
log = get_logger("sync")


@dataclass
class SyncResult:
    status: str
    detail: str = ""
    default_branch: str | None = None
    old_sha: str | None = None
    new_sha: str | None = None
    ahead: int = 0
    behind: int = 0


def git_env() -> dict[str, str]:
    env = dict(GIT_ENV)
    if "GIT_SSH_COMMAND" not in os.environ:
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    return env


async def git(repo: Path, *args: str, timeout: float = 60, nice: int = 0) -> CmdResult:
    return await run_cmd(["git", "-C", str(repo), *args], env=git_env(), timeout=timeout, nice=nice)


async def resolve_default_branch(repo: Path, remote: str, candidates: list[str]) -> str | None:
    head = await git(repo, "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD")
    if head.ok and head.out.startswith(f"{remote}/"):
        return head.out[len(remote) + 1 :]
    for namespace in (f"refs/remotes/{remote}", "refs/heads"):
        for branch in candidates:
            if (await git(repo, "show-ref", "--verify", "--quiet", f"{namespace}/{branch}")).ok:
                return branch
    return None


async def _acquire_tree_lock(path: Path, wait: float):
    """Wait for the advisory main-tree lock; return an open fd, ``None`` if absent, or
    ``False`` if still held when ``wait`` expires."""
    if not path.exists():
        return None
    deadline = time.monotonic() + wait
    while True:
        fd = os.open(path, os.O_RDONLY)
        if try_lock(fd, shared=True):
            return fd
        os.close(fd)
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.1)


async def sync_repo(
    repo: Path, cfg: SnapshotConfig, *, mode: SyncMode = "full", nice: int = 0
) -> SyncResult:
    """Fetch and, when safe, fast-forward ``repo``; classify it otherwise."""
    sc = cfg.sync
    remote = sc.remote
    if not (await git(repo, "remote", "get-url", remote)).ok:
        return SyncResult(NO_REMOTE, f"no remote named {remote!r}")

    default = await resolve_default_branch(repo, remote, cfg.export.default_branches)
    if mode == "full":
        if sc.external_sync_command:
            ext = await run_cmd(
                [*sc.external_sync_command, str(repo)], timeout=sc.timeout_seconds, nice=nice
            )
            if not ext.ok:
                return SyncResult(
                    SYNC_ERROR, f"external sync command failed: {ext.err[:300]}", default
                )
        else:
            args = ["fetch"]
            if sc.fetch_no_tags:
                args.append("--no-tags")
            if sc.fetch_prune:
                args.append("--prune")
            fetch = await git(repo, *args, remote, timeout=sc.timeout_seconds, nice=nice)
            if not fetch.ok:
                msg = "fetch timed out" if fetch.timed_out else f"fetch failed: {fetch.err[:300]}"
                return SyncResult(SYNC_ERROR, msg, default)
        default = await resolve_default_branch(repo, remote, cfg.export.default_branches)

    if default is None:
        return SyncResult(SYNC_ERROR, "cannot determine the default branch")
    tracking = f"{remote}/{default}"
    if not (await git(repo, "show-ref", "--verify", "--quiet", f"refs/remotes/{tracking}")).ok:
        return SyncResult(SYNC_ERROR, f"no remote-tracking ref {tracking}", default_branch=default)

    head = await git(repo, "symbolic-ref", "-q", "--short", "HEAD")
    current = head.out if head.ok else ""
    status = await git(repo, "status", "--porcelain", "--untracked-files=normal", timeout=120)
    if not status.ok:
        return SyncResult(SYNC_ERROR, f"git status failed: {status.err[:200]}", default)
    dirty = [line for line in status.out.splitlines() if line.strip()]
    if dirty:
        return SyncResult(
            NEEDS_HUMAN_DIRTY, f"{len(dirty)} uncommitted or untracked path(s)", default
        )
    if current != default:
        where = f"branch {current!r}" if current else "detached HEAD"
        return SyncResult(NEEDS_HUMAN_NON_DEFAULT_BRANCH, f"{where} checked out", default)

    counts = await git(repo, "rev-list", "--left-right", "--count", f"HEAD...{tracking}")
    if not counts.ok:
        return SyncResult(
            SYNC_ERROR, f"cannot compare with {tracking}: {counts.err[:200]}", default
        )
    ahead, behind = (int(x) for x in counts.out.split())
    old = (await git(repo, "rev-parse", "HEAD")).out
    if ahead and behind:
        return SyncResult(
            NEEDS_HUMAN_DIVERGED,
            f"{ahead} ahead, {behind} behind {tracking}",
            default,
            old,
            ahead=ahead,
            behind=behind,
        )
    if ahead:
        return SyncResult(
            AHEAD_LOCAL, f"{ahead} commit(s) ahead of {tracking}", default, old, ahead=ahead
        )
    if not behind:
        return SyncResult(UP_TO_DATE, tracking, default, old, old)
    if mode == "classify" or not sc.fast_forward_clean_main:
        return SyncResult(
            BEHIND, f"{behind} commit(s) behind {tracking}", default, old, behind=behind
        )

    common = await git(repo, "rev-parse", "--git-common-dir")
    lock_fd = None
    if sc.main_tree_lock_name and common.ok:
        lock_path = (repo / common.out).resolve() / sc.main_tree_lock_name
        lock_fd = await _acquire_tree_lock(lock_path, sc.main_tree_lock_wait_seconds)
        if lock_fd is False:
            return SyncResult(
                LOCKED,
                f"{sc.main_tree_lock_name} still held after {sc.main_tree_lock_wait_seconds:g}s",
                default,
                old,
                behind=behind,
            )
    try:
        merge = await git(repo, "merge", "--ff-only", "--quiet", tracking, timeout=120, nice=nice)
    finally:
        if isinstance(lock_fd, int):
            unlock(lock_fd)
            with contextlib.suppress(OSError):
                os.close(lock_fd)
    if not merge.ok:
        return SyncResult(SYNC_ERROR, f"ff-only merge failed: {merge.err[:200]}", default, old)
    new = (await git(repo, "rev-parse", "HEAD")).out
    trace(log, "fast_forwarded", repo=str(repo), old=old, new=new)
    return SyncResult(
        FAST_FORWARDED, f"{tracking} {old[:7]} -> {new[:7]}", default, old, new, behind=behind
    )
