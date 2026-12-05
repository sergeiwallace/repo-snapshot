"""Tiered (daily/weekly/monthly) and space-pressure retention over archived snapshots.

Deletion is fail-closed on three independent conditions: the folder name matches the
strict snapshot pattern, it sits directly inside the archive folder, and it carries the
ownership marker. Anything else in the archive folder, or in its siblings, is
structurally unreachable.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from ._foundation import get_logger
from .config import RemoteConfig, RetentionConfig

if TYPE_CHECKING:  # pragma: no cover
    from .remote import Rclone

GIB = 1024**3
log = get_logger("retention")


def snapshot_regex(prefix: str) -> re.Pattern[str]:
    return re.compile(rf"^{re.escape(prefix)}(\d{{8}})-(\d{{6}})$")


def parse_snapshot_time(name: str, prefix: str) -> datetime | None:
    m = snapshot_regex(prefix).match(name)
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(1)}{m.group(2)}", "%Y%m%d%H%M%S")
    except ValueError:
        return None


@dataclass
class ArchivedSnapshot:
    name: str
    when: datetime
    managed: bool
    total_bytes: int | None = None


@dataclass
class Decision:
    name: str
    action: str  # "keep" or "prune"
    reason: str
    tiers: list[str] = field(default_factory=list)
    bytes: int | None = None


def plan_retention(
    snapshots: list[ArchivedSnapshot],
    cfg: RetentionConfig,
    *,
    active_count: int,
    active_bytes: int = 0,
    remote_free_gib: float | None = None,
) -> list[Decision]:
    """Decide keep/prune for each archived snapshot (pure function, no I/O)."""
    ordered = sorted(snapshots, key=lambda s: (s.when, s.name), reverse=True)
    managed = [s for s in ordered if s.managed]
    tiers: dict[str, list[str]] = {s.name: [] for s in managed}
    for label, limit, key in (
        ("daily", cfg.keep_daily, lambda d: (d.year, d.month, d.day)),
        ("weekly", cfg.keep_weekly, lambda d: d.isocalendar()[:2]),
        ("monthly", cfg.keep_monthly, lambda d: (d.year, d.month)),
    ):
        seen: set = set()
        for s in managed:
            k = key(s.when)
            if k not in seen and len(seen) < limit:
                seen.add(k)
                tiers[s.name].append(label)

    pinned = managed[0].name if managed and cfg.protect_last_known_good else None
    decisions: dict[str, Decision] = {}
    for s in ordered:
        if not s.managed:
            decisions[s.name] = Decision(s.name, "keep", "no ownership marker", bytes=s.total_bytes)
        elif s.name == pinned:
            decisions[s.name] = Decision(
                s.name, "keep", "last known good", tiers[s.name], s.total_bytes
            )
        elif tiers[s.name]:
            decisions[s.name] = Decision(
                s.name,
                "keep",
                "within " + "/".join(tiers[s.name]) + " tier",
                tiers[s.name],
                s.total_bytes,
            )
        else:
            decisions[s.name] = Decision(
                s.name,
                "prune",
                f"outside {cfg.keep_daily}d/{cfg.keep_weekly}w/{cfg.keep_monthly}m",
                bytes=s.total_bytes,
            )

    def remaining() -> int:
        return active_count + sum(1 for d in decisions.values() if d.action == "keep")

    # minimum-keep floor: rescue the newest pruned snapshots first
    for s in ordered:
        d = decisions[s.name]
        if d.action == "prune" and remaining() < cfg.min_keep_snapshots:
            decisions[s.name] = Decision(
                s.name, "keep", "min_keep_snapshots floor", bytes=s.total_bytes
            )

    # space pressure: prune oldest eligible kept snapshots until both thresholds hold
    def kept_bytes() -> float:
        known = sum(d.bytes or 0 for d in decisions.values() if d.action == "keep")
        return (known + active_bytes) / GIB

    freed = 0.0

    def pressured() -> bool:
        over = kept_bytes() > cfg.max_total_snapshot_gib
        low = remote_free_gib is not None and remote_free_gib + freed < cfg.min_remote_free_gib
        return over or low

    for s in reversed(ordered):
        if not pressured():
            break
        d = decisions[s.name]
        if (
            d.action == "keep"
            and s.managed
            and s.name != pinned
            and remaining() > cfg.min_keep_snapshots
        ):
            decisions[s.name] = Decision(s.name, "prune", "space pressure", bytes=s.total_bytes)
            freed += (s.total_bytes or 0) / GIB
    return [decisions[s.name] for s in ordered]


@dataclass
class RetentionResult:
    decisions: list[Decision] = field(default_factory=list)
    planned: list[str] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)
    kept: int = 0
    errors: list[str] = field(default_factory=list)


def list_archive(
    rc: Rclone, remote: RemoteConfig, retention: RetentionConfig
) -> list[ArchivedSnapshot]:
    archive = remote.archive_subpath
    if not rc.dir_exists(archive):
        return []
    out = []
    for name in rc.lsf(archive, dirs_only=True):
        when = parse_snapshot_time(name, remote.snapshot_prefix)
        if when is None:
            continue
        base = f"{archive}/{name}"
        managed = retention.managed_marker in rc.lsf(base, files_only=True)
        size = None
        if managed:
            try:
                size = int(json.loads(rc.cat(f"{base}/manifest.json"))["totals"]["total_bytes"])
            except Exception:
                size = None
        out.append(ArchivedSnapshot(name, when, managed, size))
    return out


def apply_retention(
    rc: Rclone,
    remote: RemoteConfig,
    retention: RetentionConfig,
    *,
    active_count: int,
    active_bytes: int = 0,
    remote_free_gib: float | None = None,
    dry_run: bool = False,
) -> RetentionResult:
    snaps = list_archive(rc, remote, retention)
    decisions = plan_retention(
        snaps,
        retention,
        active_count=active_count,
        active_bytes=active_bytes,
        remote_free_gib=remote_free_gib,
    )
    result = RetentionResult(decisions=decisions)
    pattern = snapshot_regex(remote.snapshot_prefix)
    for d in decisions:
        if d.action == "keep":
            result.kept += 1
            continue
        result.planned.append(d.name)
        if dry_run:
            continue
        base = f"{remote.archive_subpath}/{d.name}"
        # re-verify every guard immediately before the destructive call
        if not pattern.match(d.name) or retention.managed_marker not in rc.lsf(
            base, files_only=True
        ):
            result.errors.append(f"refused to delete {d.name}: eligibility guard failed")
            result.kept += 1
            continue
        try:
            rc.purge(base)
            result.pruned.append(d.name)
            log.info("retention_pruned", snapshot=d.name, reason=d.reason)
        except Exception as exc:
            result.errors.append(f"could not delete {d.name}: {exc}")
            result.kept += 1
    return result
