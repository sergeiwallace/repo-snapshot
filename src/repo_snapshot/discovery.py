"""Repository discovery: strict, fail-closed selection of the repos to snapshot."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from ._foundation import RunFatal, redact_url, run_cmd_sync
from .config import SnapshotConfig, matches_any, path_glob_regex


@dataclass(frozen=True)
class RepoCandidate:
    name: str
    path: Path
    remote_url: str


@dataclass(frozen=True)
class ExcludedRepo:
    name: str
    reason: str
    policy: bool = True


@dataclass
class DiscoveryResult:
    repos: list[RepoCandidate] = field(default_factory=list)
    excluded: list[ExcludedRepo] = field(default_factory=list)

    @property
    def excluded_by_policy(self) -> int:
        return sum(1 for e in self.excluded if e.policy)


def normalize_remote(url: str) -> str:
    """Reduce a Git remote URL to ``host/owner/repo`` (lowercase, no scheme or credentials)."""
    u = redact_url(url.strip())
    u = re.sub(r"^[a-z][a-z0-9+.-]*://", "", u, flags=re.IGNORECASE)
    scp = re.match(r"^(?:[^@/]+@)?([^:/]+):(?!//)(.+)$", u)
    if scp:
        u = f"{scp.group(1)}/{scp.group(2)}"
    u = re.sub(r"\.git/?$", "", u).strip("/")
    return u.lower()


def owner_allowed(url: str, allowed: list[str]) -> bool:
    if not allowed:
        return True
    norm = normalize_remote(url)
    if not norm:
        return False
    parts = norm.split("/")
    for entry in allowed:
        a = entry.strip().strip("/").lower()
        if not a:
            continue
        if norm == a or norm.startswith(a + "/"):
            return True
        if "/" not in a and len(parts) > 1 and parts[1] == a:
            return True
    return False


def remote_url_of(repo: Path, remote: str) -> str:
    res = run_cmd_sync(
        ["git", "-C", str(repo), "config", "--get", f"remote.{remote}.url"], timeout=15
    )
    return redact_url(res.out) if res.ok else ""


def discover_repos(
    cfg: SnapshotConfig, *, only: list[str] | None = None, tier: int | None = None
) -> DiscoveryResult:
    """Return the personal repos to process and every directory that was excluded and why.

    Exclusion globs and symlink checks run on the directory name alone, before any Git
    or filesystem read inside the candidate. ``include_repos`` bypasses only the remote
    owner allowlist; it never overrides an exclusion glob, a denied remote pattern or the
    symlink rule.
    """
    root = cfg.projects_dir
    if not root.is_dir():
        raise RunFatal(f"projects_dir does not exist or is not a directory: {root}")
    src = cfg.source
    exclude = [path_glob_regex(g) for g in src.exclude_repos]
    selection_exclude = [path_glob_regex(g) for g in src.exclude]
    include = set(src.include_repos)
    selection_include = set(src.include)
    priority = src.priority_order()
    unlisted = len(src.priority) + 1
    wanted = set(only) if only else None
    result = DiscoveryResult()

    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        name = entry.name
        if name.startswith("."):
            continue
        is_link = entry.is_symlink()
        if not is_link and not entry.is_dir(follow_symlinks=False):
            continue
        if wanted is not None and name not in wanted:
            continue
        if src.discovery_mode == "explicit" and name not in include:
            result.excluded.append(ExcludedRepo(name, "not in include_repos (explicit mode)"))
            continue
        if selection_include and name not in selection_include:
            result.excluded.append(ExcludedRepo(name, "not in source.include"))
            continue
        if matches_any(selection_exclude, name):
            result.excluded.append(ExcludedRepo(name, "matches source.exclude"))
            continue
        if src.unlisted == "skip" and name not in priority:
            result.excluded.append(ExcludedRepo(name, "unlisted in source.priority"))
            continue
        if tier is not None and priority.get(name, (unlisted, 0))[0] != tier:
            if wanted is not None:
                result.excluded.append(ExcludedRepo(name, "outside requested priority tier"))
            continue
        if matches_any(exclude, name):
            result.excluded.append(ExcludedRepo(name, "matches exclude_repos"))
            continue
        if is_link and not src.follow_symlinks:
            result.excluded.append(ExcludedRepo(name, "symlink (follow_symlinks = false)"))
            continue
        path = Path(entry.path)
        git_marker = path / ".git"
        if not git_marker.is_dir():
            reason = "linked worktree or gitfile" if git_marker.exists() else "not a git repository"
            result.excluded.append(ExcludedRepo(name, reason, policy=git_marker.exists()))
            continue
        url = remote_url_of(path, cfg.sync.remote)
        low = url.lower()
        if any(p.lower() in low for p in src.denied_remote_patterns if p):
            result.excluded.append(ExcludedRepo(name, "remote matches denied_remote_patterns"))
            continue
        if name not in include and not owner_allowed(url, src.allowed_remote_owners):
            result.excluded.append(ExcludedRepo(name, "remote owner not in allowed_remote_owners"))
            continue
        result.repos.append(RepoCandidate(name, path, url))

    if wanted:
        missing = sorted(wanted - {r.name for r in result.repos})
        for name in missing:
            if not any(e.name == name for e in result.excluded):
                result.excluded.append(ExcludedRepo(name, "requested repo not found", policy=False))
    result.repos.sort(key=lambda repo: priority.get(repo.name, (unlisted, 0)))
    return result
