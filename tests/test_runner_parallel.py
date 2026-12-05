"""T-1.2 parallel safe sync and run-level behaviour through ``snapshot_run``."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sys
import threading
from pathlib import Path

from repo_snapshot._foundation import FileLock
from repo_snapshot.runner import RunRequest, snapshot_run

from .conftest import FAKES, git, tree_digest


def four_repos(sb):
    behind = sb.make_repo("behind")
    sb.push_upstream_commit("behind", "new.txt", "from upstream\n")
    sb.make_repo("uptodate")
    dirty = sb.make_repo("dirty")
    sb.push_upstream_commit("dirty", "new.txt", "x\n")
    (dirty / "README.md").write_text("local edit\n")
    (dirty / "scratch.txt").write_text("untracked\n")
    div = sb.make_repo("diverged")
    sb.push_upstream_commit("diverged", "up.txt", "u\n")
    sb.commit_local("diverged", "local.txt", "l\n")
    return behind, dirty, div


def drive_snapshot(sb) -> Path:
    (snap,) = [p for p in sb.projects_drive.iterdir() if p.name.startswith("snapshot-")]
    return snap


def test_given_four_repos_in_four_states_when_run_then_only_clean_behind_repo_moves_and_exit_is_10(
    sandbox,
):
    behind, dirty, div = four_repos(sandbox)
    before = {p: (tree_digest(p), git("rev-parse", "HEAD", cwd=p)) for p in (dirty, div)}
    cfg = sandbox.load("[execution]\nmax_workers = 4\n")

    summary = snapshot_run(cfg, RunRequest())

    status = {r.name: r.sync_status for r in summary.repos}
    assert status == {
        "behind": "FAST_FORWARDED",
        "uptodate": "UP_TO_DATE",
        "dirty": "NEEDS_HUMAN_DIRTY",
        "diverged": "NEEDS_HUMAN_DIVERGED",
    }
    assert (behind / "new.txt").read_text() == "from upstream\n"
    for p, (digest, head) in before.items():
        assert tree_digest(p) == digest and git("rev-parse", "HEAD", cwd=p) == head
    assert summary.exit_code == 10 and summary.fatal_error is None
    assert summary.counts.exported == 4  # healthy exports completed for every repo
    snap = drive_snapshot(sandbox)
    assert sorted(p.name for p in (snap / "zips").iterdir()) == [
        "behind.zip",
        "dirty.zip",
        "diverged.zip",
        "uptodate.zip",
    ]
    # the dirty repo's export is the committed remote ref, not its working bytes
    assert (snap / "repos" / "dirty" / "README.md").read_text() == "# dirty\n"
    assert summary.counts.needs_human == 2 and summary.counts.synced_ff == 1


def test_given_active_main_tree_lock_when_wait_expires_then_locked_head_unmoved_others_continue(
    sandbox,
):
    sandbox.make_repo("locked")
    sandbox.push_upstream_commit("locked", "new.txt", "x\n")
    sandbox.make_repo("free")
    sandbox.push_upstream_commit("free", "new.txt", "y\n")
    work = sandbox.projects / "locked"
    head = git("rev-parse", "HEAD", cwd=work)
    lock_file = work / ".git" / "main-tree.lock"
    lock_file.write_text("held")
    cfg = sandbox.load(
        '[sync]\nmain_tree_lock_name = "main-tree.lock"\nmain_tree_lock_wait_seconds = 1\n'
    )
    fd = os.open(lock_file, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        summary = snapshot_run(cfg, RunRequest())
    finally:
        os.close(fd)

    status = {r.name: r.sync_status for r in summary.repos}
    assert status == {"free": "FAST_FORWARDED", "locked": "LOCKED"}
    assert git("rev-parse", "HEAD", cwd=work) == head
    assert summary.exit_code == 10
    assert summary.counts.exported == 2


def test_given_lock_released_before_wait_expires_when_run_then_repo_is_fast_forwarded(sandbox):
    sandbox.make_repo("slowlock")
    sandbox.push_upstream_commit("slowlock", "new.txt", "x\n")
    lock_file = sandbox.projects / "slowlock" / ".git" / "main-tree.lock"
    lock_file.write_text("held")
    cfg = sandbox.load(
        '[sync]\nmain_tree_lock_name = "main-tree.lock"\nmain_tree_lock_wait_seconds = 10\n'
    )
    fd = os.open(lock_file, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    timer = threading.Timer(0.6, lambda: os.close(fd))
    timer.start()

    summary = snapshot_run(cfg, RunRequest())
    timer.join()

    assert summary.repos[0].sync_status == "FAST_FORWARDED"


def overlap(log: Path) -> int:
    events = []
    for line in log.read_text().splitlines():
        kind, _repo, t = line.split()
        events.append((float(t), 1 if kind == "start" else -1))
    live = peak = 0
    for _t, delta in sorted(events):
        live += delta
        peak = max(peak, live)
    return peak


def slow_cfg(sb, workers: int, log: Path, monkeypatch):
    monkeypatch.setenv("SLOW_SYNC_LOG", str(log))
    cmd = json.dumps([sys.executable, str(FAKES / "slow_sync.py")])
    return sb.load(f"[execution]\nmax_workers = {workers}\n[sync]\nexternal_sync_command = {cmd}\n")


def test_given_four_workers_when_four_repos_sync_then_subprocesses_overlap(
    sandbox, tmp_path, monkeypatch
):
    for n in "abcd":
        sandbox.make_repo(n)
    log = tmp_path / "slow.log"

    summary = snapshot_run(slow_cfg(sandbox, 4, log, monkeypatch), RunRequest(mode="sync"))

    assert summary.exit_code == 0
    assert overlap(log) == 4


def test_given_max_workers_two_when_four_repos_sync_then_concurrency_is_bounded_at_two(
    sandbox, tmp_path, monkeypatch
):
    for n in "abcd":
        sandbox.make_repo(n)
    log = tmp_path / "slow.log"

    snapshot_run(slow_cfg(sandbox, 2, log, monkeypatch), RunRequest(mode="sync"))

    assert overlap(log) == 2


def test_given_one_repo_with_destroyed_objects_when_run_then_only_it_fails_and_run_continues(
    sandbox,
):
    sandbox.make_repo("good")
    broken = sandbox.make_repo("broken")
    shutil.rmtree(broken / ".git" / "objects")
    (broken / ".git" / "objects").mkdir()
    cfg = sandbox.load()

    summary = snapshot_run(cfg, RunRequest(skip_sync=True))  # a fetch would heal the objects

    by = {r.name: r for r in summary.repos}
    assert by["good"].export_status == "EXPORTED"
    assert by["broken"].export_status == "FAILED" and by["broken"].error
    assert summary.exit_code == 10
    assert not (drive_snapshot(sandbox) / "zips" / "broken.zip").exists()


def test_given_every_repo_fails_when_run_then_exit_3_and_previous_snapshot_is_untouched(sandbox):
    old = sandbox.seed_snapshot("", "snapshot-20260101-000000")
    broken = sandbox.make_repo("broken")
    shutil.rmtree(broken / ".git" / "objects")
    (broken / ".git" / "objects").mkdir()
    cfg = sandbox.load()
    sandbox.reset_logs()

    summary = snapshot_run(cfg, RunRequest(skip_sync=True))

    assert summary.exit_code == 3
    assert "no repository was exported" in (summary.fatal_error or "")
    assert old.is_dir() and (old / "MANIFEST.md").exists()
    assert sandbox.calls_of("copy") == [] and sandbox.calls_of("moveto") == []


def test_given_another_run_holds_the_lock_when_run_then_exit_3_without_touching_anything(sandbox):
    sandbox.make_repo("r")
    cfg = sandbox.load()
    sandbox.reset_logs()
    with FileLock(cfg.state_dir / "run.lock") as lock:
        assert lock.acquire(0)
        summary = snapshot_run(cfg, RunRequest())

    assert summary.exit_code == 3 and "another repo-snapshot run" in (summary.fatal_error or "")
    assert sandbox.rclone_calls() == [] and sandbox.git_calls() == []


def test_given_dry_run_when_run_then_nothing_is_written_locally_or_remotely(sandbox):
    behind, dirty, _ = four_repos(sandbox)
    head = git("rev-parse", "HEAD", cwd=behind)
    cfg = sandbox.load()
    sandbox.reset_logs()
    before_drive = sorted(p.name for p in sandbox.projects_drive.iterdir())

    summary = snapshot_run(cfg, RunRequest(dry_run=True))

    assert summary.dry_run and summary.exit_code == 10  # dirty/diverged still need a human
    assert git("rev-parse", "HEAD", cwd=behind) == head  # not fast-forwarded
    assert sorted(p.name for p in sandbox.projects_drive.iterdir()) == before_drive
    assert not (cfg.state_dir / "last-run.json").exists()
    assert {r.export_status for r in summary.repos} == {"PLANNED"}
    assert any("no fetch was performed" in w for w in summary.warnings)
    mutating = {"copy", "moveto", "purge", "rcat", "mkdir", "delete"}
    assert not (mutating & {c[0] for c in sandbox.rclone_calls()})
    assert not any(" fetch" in c or " merge" in c for c in sandbox.git_calls())


def test_given_completed_run_when_inspecting_state_then_last_run_json_has_the_contract_fields(
    sandbox,
):
    sandbox.make_repo("r")
    cfg = sandbox.load()

    summary = snapshot_run(cfg, RunRequest())

    doc = json.loads((cfg.state_dir / "last-run.json").read_text())
    assert (cfg.state_dir / "last-run.json").stat().st_mode & 0o777 == 0o600
    assert {
        "schema_version",
        "run_id",
        "started_at_utc",
        "finished_at_utc",
        "duration_seconds",
        "snapshot_name",
        "remote_path",
        "dry_run",
        "exit_code",
        "log_path",
        "counts",
        "totals",
        "archive",
        "warnings",
        "repos",
    } <= set(doc)
    assert doc["exit_code"] == summary.exit_code == 0
    assert doc["remote_path"] == f"gdrive:Projects/{summary.snapshot_name}"
