"""Acceptance criteria for resumable upload through its CLI entry point."""

import json


def test_timeout_leaves_only_failed_files_outstanding_and_rerun_resumes(sandbox, monkeypatch):
    sandbox.make_repo("small", {"ok": "ok"})
    sandbox.make_repo("large", {f"part-{i}": "12345678" for i in range(4)})
    config = sandbox.write_config(
        """
[export]
emit_zips = false
[remote]
batch_max_files = 2
batch_max_bytes = 16
batch_timeout_seconds = 0.5
batch_retries = 0
"""
    )
    monkeypatch.setenv("FAKE_RCLONE_TIMEOUT_FILE", "repos/large/part-1")
    failed = sandbox.cli("run", "--config", str(config), "--json")

    assert failed.returncode == 3, failed.stderr
    name = json.loads(failed.stdout)["snapshot_name"]
    staged = sandbox.projects_drive / f".staging-{name}"
    assert (staged / ".sync-incomplete").is_file()
    assert (staged / "repos/small/ok").is_file()
    assert (staged / "repos/large/part-3").is_file()
    progress_path = sandbox.state_dir / "progress.json"
    before = progress_path.stat()
    status = sandbox.cli("status", "--config", str(config), "--json", check=True)
    progress = json.loads(progress_path.read_text())
    after = progress_path.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    assert json.loads(status.stdout)["upload"]["outstanding"] == progress["outstanding"]
    assert len(progress["outstanding"]) == 1
    batches = progress["batches"]
    failed_batch = batches[progress["outstanding"][0]]
    assert failed_batch["files"] == ["repos/large/part-1"]
    assert failed_batch["attempts"] == 1 and failed_batch["duration_seconds"] >= 0.5
    assert all(batch["bytes"] <= 16 for batch in batches.values() if batch["group"] == "large")
    (staged / "repos/large/part-2").rename(sandbox.root / "simulated-drive-loss")

    monkeypatch.delenv("FAKE_RCLONE_TIMEOUT_FILE")
    sandbox.reset_logs()
    done = sandbox.cli("run", "--config", str(config), "--json", check=True)
    assert json.loads(done.stdout)["snapshot_name"] == name
    assert (sandbox.projects_drive / name / "repos/large/part-1").read_text() == "12345678"
    assert not (sandbox.projects_drive / name / ".sync-incomplete").exists()
    assert not staged.exists()
    assert "repos/large/part-1" in {f for sent in sandbox.rclone_transfers() for f in sent}
    assert (sandbox.projects_drive / name / "repos/large/part-2").read_text() == "12345678"
    assert all(
        "repos/small/ok" not in files and "repos/large/part-3" not in files
        for files in sandbox.rclone_transfers()
    )
    assert all("--checksum" in call for call in sandbox.calls_of("copy"))
    assert not [c for c in sandbox.calls_of("lsjson") if "--recursive" in c]
    assert len(progress["superseded"]) == 1
    complete = progress_path.stat()
    assert (before.st_ino, before.st_mtime_ns) != (complete.st_ino, complete.st_mtime_ns)


def test_parallel_batches_spread_across_repos_and_respect_count_and_byte_limits(sandbox):
    sandbox.make_repo("small", {f"file-{n}": "x" for n in range(5)})
    sandbox.make_repo("large", {f"file-{n}": "x" * 7 for n in range(4)})
    config = sandbox.write_config(
        """
[export]
emit_zips = false
[remote]
batch_parallelism = 2
batch_max_files = 3
batch_max_bytes = 15
batch_adaptive = false
"""
    )

    done = sandbox.cli("run", "--config", str(config), "--json", check=True)

    progress = json.loads((sandbox.state_dir / "progress.json").read_text())
    batches = progress["batches"].values()
    assert sorted(len(b["files"]) for b in batches if b["group"] == "small") == [2, 3]
    assert sorted(b["bytes"] for b in batches if b["group"] == "large") == [14, 14]
    events = [
        line
        for line in done.stderr.splitlines()
        if "batch_started" in line or "batch_finished" in line
    ]
    assert "batch_started" in events[0] and "repo=small" in events[0]
    assert "batch_started" in events[1] and "repo=large" in events[1]
    for line in events:
        assert "bytes_per_second=" in line and "eta_seconds=" in line
    assert json.loads(done.stdout)["upload"]["complete"]


def test_required_file_verification_uses_the_batch_retry_budget(sandbox, monkeypatch):
    sandbox.make_repo("repo", {"file": "public"})
    config = sandbox.write_config(
        "[export]\nemit_zips = false\n[remote]\nbatch_retries = 1\nbatch_adaptive = false\n"
    )
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "size:notfound")

    failed = sandbox.cli("run", "--config", str(config), "--json")

    assert failed.returncode == 3
    result = json.loads(failed.stdout)
    (batch,) = result["upload"]["outstanding_batches"]
    assert batch["repo"] == "snapshot/metadata" and batch["state"] == "failed"
    progress = json.loads((sandbox.state_dir / "progress.json").read_text())
    assert progress["batches"][batch["id"]]["attempts"] == 2
    assert result["upload"]["done"] == 1
    assert sandbox.calls_of("moveto") == []
    assert not (sandbox.projects_drive / "LATEST_SNAPSHOT.md").exists()


def test_export_globs_are_recorded_in_both_manifests(sandbox):
    sandbox.make_repo("large", {"docs/evidence/one/render.png": "image", "readme": "keep"})
    config = sandbox.write_config(
        '[export]\nrepo_exclude_paths = { large = ["docs/evidence/**/*.png"] }\n'
    )

    done = sandbox.cli("run", "--config", str(config), "--json", check=True)

    snap = sandbox.projects_drive / json.loads(done.stdout)["snapshot_name"]
    assert not (snap / "repos/large/docs/evidence/one/render.png").exists()
    (entry,) = json.loads((snap / "manifest.json").read_text())["repos"]
    assert entry["excluded_files"] == 1
    assert entry["export_exclude_paths"] == ["docs/evidence/**/*.png"]
    assert "docs/evidence/**/*.png" in (snap / "MANIFEST.md").read_text()
