"""T-1.4 atomic promotion, archive and tiered retention against the recording fake rclone."""

from __future__ import annotations

import json
from datetime import datetime

from repo_snapshot.config import RetentionConfig
from repo_snapshot.retention import ArchivedSnapshot, plan_retention
from repo_snapshot.runner import ArchiveRequest, RunRequest, snapshot_archive, snapshot_run

MANAGED_ARCHIVE = [
    "20261130-120000",
    "20261129-120000",
    "20261128-120000",
    "20261127-120000",
    "20261126-120000",
    "20261125-120000",
    "20261124-120000",  # seven daily
    "20261123-120000",  # same ISO week as the 29th, outside the daily window: pruned
    "20261116-120000",
    "20261109-120000",  # weekly keeps
    "20261102-120000",  # fifth week: pruned
    "20261026-120000",
    "20260926-120000",  # monthly keeps
    "20260826-120000",
    "20260726-120000",  # older months: pruned
]
EXPECTED_PRUNED = {
    "snapshot-20261123-120000",
    "snapshot-20261102-120000",
    "snapshot-20260826-120000",
    "snapshot-20260726-120000",
}


def seed_drive(sb):
    sb.seed_snapshot("", "snapshot-20261201-221000", managed=False)  # a prior hand-made snapshot
    for ts in MANAGED_ARCHIVE:
        sb.seed_snapshot("Archive/snapshots", f"snapshot-{ts}")
    sb.seed_snapshot("Archive/snapshots", "snapshot-20260101-000000", managed=False)
    sb.seed_snapshot("Archive/snapshots", "snapshot-latest-backup")  # marker, non-matching name
    sb.seed_snapshot("Archive", "snapshot-20250101-000000")  # marker, but not in Archive/snapshots
    (sb.projects_drive / "Archive" / "agora").mkdir(parents=True)
    (sb.projects_drive / "Archive" / "agora" / "notes.md").write_text("keep me\n")
    (sb.projects_drive / "ai-harness" / "main").mkdir(parents=True)
    (sb.projects_drive / "ai-harness" / "main" / "doc.md").write_text("mirror\n")
    (sb.projects_drive / ".staging-snapshot-20250101-000000").mkdir()


def test_given_seeded_drive_when_run_completes_then_promote_archive_pointer_and_prune_are_exact(
    sandbox,
):
    seed_drive(sandbox)
    sandbox.make_repo("r")
    cfg = sandbox.load()
    sandbox.reset_logs()

    summary = snapshot_run(cfg, RunRequest())

    assert summary.exit_code == 0, summary.fatal_error
    drive = sandbox.projects_drive
    new = summary.snapshot_name
    assert (drive / new / ".repo-snapshot-managed").exists()
    assert (drive / new / "zips" / "r.zip").exists()
    assert not (drive / f".staging-{new}").exists()
    # the only top-level snapshot is the new one; the prior one moved to the archive
    assert [p.name for p in drive.iterdir() if p.name.startswith("snapshot-")] == [new]
    archive = drive / "Archive" / "snapshots"
    assert (archive / "snapshot-20261201-221000" / "MANIFEST.md").exists()
    assert summary.archive.moved_to_archive == ["snapshot-20261201-221000"]
    # exactly the out-of-tier managed snapshots were pruned
    assert set(summary.archive.pruned_from_archive) == EXPECTED_PRUNED
    remaining = {p.name for p in archive.iterdir()}
    assert not (EXPECTED_PRUNED & remaining)
    assert {f"snapshot-{t}" for t in MANAGED_ARCHIVE} - EXPECTED_PRUNED <= remaining
    # never-deletable things survive: unmarked, wrongly named, siblings, other trees
    assert {"snapshot-20260101-000000", "snapshot-latest-backup"} <= remaining
    assert (drive / "Archive" / "snapshot-20250101-000000" / ".repo-snapshot-managed").exists()
    assert (drive / "Archive" / "agora" / "notes.md").read_text() == "keep me\n"
    assert (drive / "ai-harness" / "main" / "doc.md").exists()
    # stale staging swept, pointer written
    assert not (drive / ".staging-snapshot-20250101-000000").exists()
    pointer = (drive / "LATEST_SNAPSHOT.md").read_text()
    assert new in pointer and "How to Use This Snapshot" in pointer
    # Archive the previous folder and move it before copying batches into it.
    calls = [
        (c[0], c[1:3])
        for c in sandbox.rclone_calls()
        if c[0] in {"copy", "moveto", "sync", "purge"}
    ]
    verbs = [v for v, _ in calls]
    assert verbs[0] == "copy" and calls[0][1][1].endswith(
        "Archive/snapshots/snapshot-20261201-221000"
    )
    assert verbs[1] == "moveto" and calls[1][1][1].endswith(f"/{new}")
    assert verbs[2] == "copy" and calls[2][1][1].endswith(f"/{new}")
    assert "--files-from-raw" in sandbox.calls_of("copy")[1]
    purged = {args[0].rsplit("/", 1)[1] for v, args in calls if v == "purge"}
    assert purged == EXPECTED_PRUNED | {".staging-snapshot-20250101-000000"}
    assert all(
        "/Archive/snapshots/" in args[0] or ".staging-" in args[0]
        for v, args in calls
        if v == "purge"
    )


def test_given_a_run_when_archive_previous_disabled_by_flag_then_prior_snapshot_stays_in_place(
    sandbox,
):
    sandbox.seed_snapshot("", "snapshot-20261201-221000")
    sandbox.make_repo("r")

    summary = snapshot_run(sandbox.load(), RunRequest(skip_archive=True))

    assert summary.archive.moved_to_archive == []
    assert (sandbox.projects_drive / "snapshot-20261201-221000").is_dir()


def test_given_expired_token_at_preflight_when_run_then_exit_3_no_mutation_and_staging_clean(
    sandbox, tmp_path, monkeypatch
):
    sandbox.make_repo("r")
    old = sandbox.seed_snapshot("", "snapshot-20261201-221000")
    staging_root = tmp_path / "stage-root"
    cfg = sandbox.load(f'[export]\nstaging_root = "{staging_root}"\n')
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "lsd:expired")
    sandbox.reset_logs()

    summary = snapshot_run(cfg, RunRequest())

    assert summary.exit_code == 3
    assert "authentication" in (summary.fatal_error or "")
    assert not ({"copy", "moveto", "purge"} & {c[0] for c in sandbox.rclone_calls()})
    assert old.is_dir()
    assert not staging_root.exists() or list(staging_root.iterdir()) == []


def test_given_token_expiring_during_upload_when_run_then_exit_3_nothing_promoted_staging_removed(
    sandbox, tmp_path, monkeypatch
):
    sandbox.make_repo("r")
    old = sandbox.seed_snapshot("", "snapshot-20261201-221000")
    staging_root = tmp_path / "stage-root"
    cfg = sandbox.load(f'[export]\nstaging_root = "{staging_root}"\n')
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "copy:expired")
    sandbox.reset_logs()

    summary = snapshot_run(cfg, RunRequest())

    assert summary.exit_code == 3
    assert "reconnect" in (summary.fatal_error or "")
    assert not ({"moveto", "purge"} & {c[0] for c in sandbox.rclone_calls()})
    assert old.is_dir() and not (sandbox.projects_drive / "Archive").exists()
    assert list(staging_root.iterdir()) == []


def test_given_unreachable_remote_root_when_run_then_exit_3_with_zero_mutating_calls(
    sandbox, monkeypatch
):
    sandbox.make_repo("r")
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "lsd:notfound")
    sandbox.reset_logs()

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert summary.exit_code == 3 and "lsd failed" in (summary.fatal_error or "")
    assert {c[0] for c in sandbox.rclone_calls()} == {"lsd"}


def test_given_pointer_write_fails_after_promotion_when_run_then_snapshot_is_live_and_exit_10(
    sandbox, monkeypatch
):
    sandbox.make_repo("r")
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "pointer:expired")

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert (sandbox.projects_drive / summary.snapshot_name / "MANIFEST.md").exists()
    assert summary.exit_code == 10 and summary.fatal_error is None
    assert any("LATEST_SNAPSHOT.md" in w for w in summary.warnings)


def test_given_archive_dry_run_when_executed_then_plan_is_reported_and_nothing_is_deleted(
    sandbox,
):
    seed_drive(sandbox)
    sandbox.seed_snapshot("", "snapshot-20261202-040000")
    cfg = sandbox.load()
    sandbox.reset_logs()

    summary = snapshot_archive(cfg, ArchiveRequest(dry_run=True))

    assert summary.exit_code == 0
    assert set(summary.archive.would_prune) == EXPECTED_PRUNED
    assert not ({"moveto", "purge"} & {c[0] for c in sandbox.rclone_calls()})
    assert (sandbox.projects_drive / "snapshot-20261201-221000").is_dir()


def test_given_archive_command_when_not_dry_run_then_superseded_move_and_pruned_snapshots_go(
    sandbox,
):
    seed_drive(sandbox)
    sandbox.seed_snapshot("", "snapshot-20261202-040000")

    summary = snapshot_archive(sandbox.load(), ArchiveRequest(dry_run=False))

    assert summary.archive.moved_to_archive == ["snapshot-20261201-221000"]
    assert set(summary.archive.pruned_from_archive) == EXPECTED_PRUNED
    assert (sandbox.projects_drive / "snapshot-20261202-040000").is_dir()


# -- pure policy: floor, pinning and space pressure -------------------------------------


def snaps(*stamps: str, size: int | None = None, managed: bool = True):
    return [
        ArchivedSnapshot(f"snapshot-{s}", datetime.strptime(s, "%Y%m%d-%H%M%S"), managed, size)
        for s in stamps
    ]


def test_given_no_tiers_when_planning_then_min_keep_floor_rescues_the_newest_and_last_known_good_is_pinned():
    cfg = RetentionConfig(keep_daily=0, keep_weekly=0, keep_monthly=0, min_keep_snapshots=3)
    s = snaps("20261104-000000", "20261103-000000", "20261102-000000", "20261101-000000")

    decisions = {d.name: d for d in plan_retention(s, cfg, active_count=1)}

    assert decisions["snapshot-20261104-000000"].reason == "last known good"
    assert decisions["snapshot-20261103-000000"].reason == "min_keep_snapshots floor"
    assert {n for n, d in decisions.items() if d.action == "prune"} == {
        "snapshot-20261102-000000",
        "snapshot-20261101-000000",
    }


def test_given_space_pressure_when_planning_then_oldest_go_first_but_never_below_floor_or_pinned():
    cfg = RetentionConfig(keep_daily=10, min_keep_snapshots=3, max_total_snapshot_gib=1.0)
    gib = 1024**3
    s = snaps("20261105-000000", "20261104-000000", "20261103-000000", "20261102-000000", size=gib)

    decisions = {d.name: d.action for d in plan_retention(s, cfg, active_count=1, active_bytes=gib)}

    assert decisions["snapshot-20261105-000000"] == "keep"  # last known good
    assert decisions["snapshot-20261102-000000"] == "prune"
    assert decisions["snapshot-20261103-000000"] == "prune"
    # floor: 1 active + at least 2 archived must remain
    assert sum(1 for a in decisions.values() if a == "keep") == 2


def test_given_low_remote_free_space_when_planning_then_prunes_oldest_until_threshold_is_met():
    cfg = RetentionConfig(
        keep_daily=10,
        min_keep_snapshots=2,
        min_remote_free_gib=100.0,
        max_total_snapshot_gib=1000.0,
    )
    gib = 1024**3
    s = snaps("20261105-000000", "20261104-000000", "20261103-000000", size=60 * gib)

    decisions = {
        d.name: d.action for d in plan_retention(s, cfg, active_count=1, remote_free_gib=50.0)
    }

    # freeing one 60 GiB snapshot reaches 110 GiB free: only the oldest is pruned
    assert decisions == {
        "snapshot-20261105-000000": "keep",
        "snapshot-20261104-000000": "keep",
        "snapshot-20261103-000000": "prune",
    }


def test_given_unmanaged_snapshots_when_planning_then_they_are_always_kept():
    cfg = RetentionConfig(keep_daily=0, keep_weekly=0, keep_monthly=0, min_keep_snapshots=1)
    s = snaps("20250101-000000", managed=False)

    assert [d.action for d in plan_retention(s, cfg, active_count=1)] == ["keep"]


def test_given_manifest_without_totals_when_retention_runs_then_sizes_are_unknown_not_fatal(
    sandbox,
):
    d = sandbox.seed_snapshot("Archive/snapshots", "snapshot-20261001-000000")
    (d / "manifest.json").write_text(json.dumps({"nope": 1}))
    sandbox.make_repo("r")

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert summary.exit_code == 0
