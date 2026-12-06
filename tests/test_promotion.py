"""Rename-and-sync promotion: only changed files upload, and a partial run resumes in place."""

from __future__ import annotations

from repo_snapshot.runner import RunRequest, snapshot_run

PREVIOUS = "snapshot-20260102-000000"
ARCHIVED = "snapshot-20260101-000000"
MARKER = ".sync-incomplete"


def first_run_then_age_it(sandbox, name=PREVIOUS):
    """A cold run (no previous snapshot), then make its folder look a day old."""
    first = snapshot_run(sandbox.load(), RunRequest())
    assert first.exit_code == 0, first.fatal_error
    drive = sandbox.projects_drive
    (drive / first.snapshot_name).rename(drive / name)
    sandbox.reset_logs()


def test_given_no_previous_snapshot_when_run_then_the_tree_is_staged_and_moved_whole(sandbox):
    sandbox.make_repo("r")

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert summary.exit_code == 0, summary.fatal_error
    assert sandbox.calls_of("sync") == []
    assert [c[0] for c in sandbox.rclone_calls() if c[0] in {"copy", "moveto"}] == [
        "copy",
        "moveto",
    ]
    assert (sandbox.projects_drive / summary.snapshot_name / "zips" / "r.zip").is_file()


def test_given_unchanged_repo_when_next_run_then_only_the_manifests_upload(sandbox):
    sandbox.make_repo("r")
    first_run_then_age_it(sandbox)

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert summary.exit_code == 0, summary.fatal_error
    sent = set(sandbox.rclone_transfers()[-1])
    assert sent <= {".repo-snapshot-managed", "MANIFEST.md", "manifest.json"}
    assert "--checksum" in sandbox.calls_of("sync")[0]
    drive = sandbox.projects_drive
    assert not (drive / PREVIOUS).exists()
    assert (drive / summary.snapshot_name / "zips" / "r.zip").is_file()
    assert summary.archive.moved_to_archive == [PREVIOUS]


def test_given_changed_repo_when_next_run_then_its_zip_uploads(sandbox):
    sandbox.make_repo("r")
    sandbox.make_repo("quiet")
    first_run_then_age_it(sandbox)
    sandbox.push_upstream_commit("r", "new.txt", "new\n")

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert summary.exit_code == 0, summary.fatal_error
    sent = sandbox.rclone_transfers()[-1]
    assert "zips/r.zip" in sent and "zips/quiet.zip" not in sent


def test_given_previous_snapshot_when_promoted_then_archive_keeps_zips_and_manifests_only(sandbox):
    sandbox.make_repo("r")
    first_run_then_age_it(sandbox)
    assert (sandbox.projects_drive / PREVIOUS / "repos").is_dir()

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert summary.exit_code == 0, summary.fatal_error
    kept = sandbox.projects_drive / "Archive" / "snapshots" / PREVIOUS
    assert sorted(p.name for p in kept.iterdir()) == [
        ".repo-snapshot-managed",
        "MANIFEST.md",
        "manifest.json",
        "zips",
    ]
    assert (kept / "zips" / "r.zip").is_file()


def test_given_archive_copy_fails_when_run_then_previous_snapshot_is_untouched(
    sandbox, monkeypatch
):
    sandbox.make_repo("r")
    first_run_then_age_it(sandbox)
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "size")

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert summary.exit_code != 0
    drive = sandbox.projects_drive
    assert (drive / PREVIOUS / ".repo-snapshot-managed").is_file()
    assert not (drive / PREVIOUS / MARKER).exists()
    assert {"moveto", "sync"}.isdisjoint(c[0] for c in sandbox.rclone_calls())


def test_given_sync_fails_after_rename_when_next_run_then_it_resumes_into_the_same_folder(
    sandbox, monkeypatch
):
    sandbox.make_repo("r")
    first_run_then_age_it(sandbox)
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "sync")

    failed = snapshot_run(sandbox.load(), RunRequest())

    assert failed.exit_code != 0
    assert "resumes the sync into the same folder" in (failed.fatal_error or "")
    drive = sandbox.projects_drive
    held = drive / failed.snapshot_name
    assert (held / MARKER).is_file() and not (drive / PREVIOUS).exists()
    archived = sorted(p.name for p in (drive / "Archive" / "snapshots").iterdir())
    assert archived == [PREVIOUS]

    monkeypatch.delenv("FAKE_RCLONE_FAIL")
    held.rename(drive / "snapshot-20260103-000000")
    sandbox.reset_logs()
    resumed = snapshot_run(sandbox.load(), RunRequest())

    assert resumed.exit_code == 0, resumed.fatal_error
    live = [p for p in drive.iterdir() if p.name.startswith("snapshot-")]
    assert [p.name for p in live] == [resumed.snapshot_name]
    assert not (live[0] / MARKER).exists()
    assert (live[0] / "zips" / "r.zip").is_file()
    assert sorted(p.name for p in (drive / "Archive" / "snapshots").iterdir()) == archived
    assert resumed.archive.moved_to_archive == []


def test_given_final_folder_already_exists_when_run_then_sync_resumes_without_a_rename(sandbox):
    sandbox.make_repo("r")
    cfg = sandbox.load()
    done = snapshot_run(cfg, RunRequest())
    assert done.exit_code == 0, done.fatal_error
    drive = sandbox.projects_drive
    (drive / done.snapshot_name / "zips" / "r.zip").unlink()
    (drive / done.snapshot_name / MARKER).write_text("update in progress\n")
    sandbox.reset_logs()

    from repo_snapshot import runner

    real = runner.snapshot_timestamp
    runner.snapshot_timestamp = lambda c, now: (done.snapshot_name.removeprefix("snapshot-"), now)
    try:
        again = snapshot_run(cfg, RunRequest())
    finally:
        runner.snapshot_timestamp = real

    assert again.exit_code == 0, again.fatal_error
    assert sandbox.calls_of("moveto") == [] and sandbox.calls_of("copy") == []
    assert (drive / done.snapshot_name / "zips" / "r.zip").is_file()
    assert not (drive / done.snapshot_name / MARKER).exists()


def test_given_incomplete_local_tree_when_promoting_then_nothing_on_the_drive_changes(sandbox):
    import pytest

    from repo_snapshot.remote import Rclone, RemoteError, promote_and_archive
    from repo_snapshot.runner import utc_now

    sandbox.make_repo("r")
    first_run_then_age_it(sandbox)
    cfg = sandbox.load()
    staged = sandbox.root / "half-built"
    staged.mkdir()
    (staged / "MANIFEST.md").write_text("# partial\n")

    with pytest.raises(RemoteError, match="local snapshot is missing"):
        promote_and_archive(
            Rclone(cfg),
            cfg,
            staged,
            "20260109-000000",
            utc_now(),
            expected_files=[".repo-snapshot-managed", "MANIFEST.md", "zips/r.zip"],
            repo_count=1,
            total_bytes=0,
        )

    assert {"copy", "moveto", "sync"}.isdisjoint(c[0] for c in sandbox.rclone_calls())
    assert (sandbox.projects_drive / PREVIOUS / "zips" / "r.zip").is_file()


def test_given_a_repo_left_the_snapshot_when_next_run_then_its_subtree_is_purged_before_the_sync(
    sandbox,
):
    sandbox.make_repo("r")
    sandbox.make_repo("gone")
    first_run_then_age_it(sandbox)
    (sandbox.projects / "gone").rename(sandbox.root / "moved-away")

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert summary.exit_code == 0, summary.fatal_error
    live = sandbox.projects_drive / summary.snapshot_name
    assert not (live / "repos" / "gone").exists() and not (live / "zips" / "gone.zip").exists()
    assert (live / "repos" / "r").is_dir() and (live / "zips" / "r.zip").is_file()
    order = [c[0] for c in sandbox.rclone_calls() if c[0] in {"purge", "sync"}]
    assert order == ["purge", "sync"]
    purged = sandbox.calls_of("purge")
    assert len(purged) == 1 and purged[0][1].endswith(f"{summary.snapshot_name}/repos/gone")


def test_given_the_service_manager_terminates_the_run_then_the_kill_is_recorded(
    sandbox, monkeypatch
):
    import json
    import os
    import signal

    from repo_snapshot import runner

    sandbox.make_repo("r")

    async def killed(*_args):
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(runner, "_run_async", killed)
    cfg = sandbox.load()

    summary = snapshot_run(cfg, RunRequest())

    assert summary.exit_code != 0
    assert "terminated by signal SIGTERM" in (summary.fatal_error or "")
    recorded = json.loads((cfg.state_dir / "last-run.json").read_text("utf-8"))
    assert recorded["run_id"] == summary.run_id
