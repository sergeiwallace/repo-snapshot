"""T-1.3 secret pre-flight: filename guard and gitleaks layer, fail_repo vs fail_run."""

from __future__ import annotations

import json

from repo_snapshot.runner import RunRequest, snapshot_run

SECRET_VALUE = "S3CR3T_VALUE_9f8e7d6c"
LEAK = "FAKE_LEAK_ABCDEFGH12"
KEEP_ENV = "[export]\nexclude_paths = []\n"  # disable path exclusions: the guard must stop it


def all_text(sb) -> str:
    """Everything a run wrote that a leak could hide in: logs, summary, state, drive tree."""
    chunks = []
    for root in (sb.home, sb.drive):
        for p in root.rglob("*"):
            if p.is_file() and p.suffix != ".zip":
                chunks.append(p.read_text(errors="ignore"))
    return "\n".join(chunks)


def snapshot_dirs(sb):
    return [p for p in sb.projects_drive.iterdir() if p.name.startswith("snapshot-")]


def test_given_tracked_env_file_when_fail_repo_then_that_repo_is_dropped_others_upload_exit_10(
    sandbox,
):
    sandbox.make_repo("leaky", {"app.py": "x=1\n", ".env": f"TOKEN={SECRET_VALUE}\n"})
    sandbox.make_repo("clean", {"app.py": "y=2\n"})
    cfg = sandbox.load(KEEP_ENV)

    summary = snapshot_run(cfg, RunRequest())

    by = {r.name: r for r in summary.repos}
    assert by["leaky"].export_status == "BLOCKED_SECRET"
    assert ".env" in (by["leaky"].error or "")
    assert by["clean"].export_status == "EXPORTED"
    assert summary.exit_code == 10 and summary.counts.secret_blocked == 1
    (snap,) = snapshot_dirs(sandbox)
    assert (snap / "zips" / "clean.zip").exists()
    assert not (snap / "zips" / "leaky.zip").exists()
    assert not (snap / "repos" / "leaky").exists()
    manifest = json.loads((snap / "manifest.json").read_text())
    assert [f["name"] for f in manifest["failed"]] == ["leaky"]


def test_given_secret_in_content_when_scanned_then_blocked_with_rule_id_and_value_never_logged(
    sandbox,
):
    sandbox.make_repo("leaky", {"notes.txt": f"key = {LEAK}\nand {SECRET_VALUE}\n"})
    sandbox.make_repo("clean", {"app.py": "y=2\n"})
    sandbox.write_config()

    res = sandbox.cli("run", "--config", str(sandbox.config_path))

    assert res.returncode == 10, res.stderr
    assert "BLOCKED_SECRET" in res.stdout
    assert "fake-leak" in res.stdout and "notes.txt" in res.stdout
    for text in (res.stdout, res.stderr, all_text(sandbox)):
        assert LEAK not in text and SECRET_VALUE not in text
    (snap,) = snapshot_dirs(sandbox)
    assert not (snap / "repos" / "leaky").exists()


def test_given_fail_run_policy_when_secret_found_then_exit_3_nothing_uploaded_and_staging_removed(
    sandbox, tmp_path, monkeypatch
):
    sandbox.make_repo("leaky", {".env": f"TOKEN={SECRET_VALUE}\n"})
    sandbox.make_repo("clean", {"app.py": "y=2\n"})
    staging_root = tmp_path / "staging-root"
    cfg = sandbox.load(
        f'[secret_scan]\non_finding = "fail_run"\n[export]\nexclude_paths = []\n'
        f'staging_root = "{staging_root}"\n'
    )
    sandbox.reset_logs()

    summary = snapshot_run(cfg, RunRequest())

    assert summary.exit_code == 3
    assert "fail_run" in (summary.fatal_error or "")
    assert SECRET_VALUE not in (summary.fatal_error or "")
    assert snapshot_dirs(sandbox) == []
    assert sandbox.calls_of("copy") == [] and sandbox.calls_of("moveto") == []
    assert list(staging_root.iterdir()) == []


def test_given_gitleaks_missing_and_required_when_run_then_exit_3_before_any_remote_call(
    sandbox,
):
    sandbox.make_repo("r")
    (sandbox.bin / "gitleaks").unlink()
    cfg = sandbox.load()
    sandbox.reset_logs()

    summary = snapshot_run(cfg, RunRequest())

    assert summary.exit_code == 3
    assert "gitleaks" in (summary.fatal_error or "")
    assert sandbox.rclone_calls() == []


def test_given_gitleaks_missing_and_not_required_when_run_then_filename_guard_still_blocks(
    sandbox,
):
    sandbox.make_repo("leaky", {".env": "A=1\n"})
    sandbox.make_repo("clean", {"app.py": "y=2\n"})
    (sandbox.bin / "gitleaks").unlink()
    cfg = sandbox.load(KEEP_ENV + "[secret_scan]\nrequired = false\n")

    summary = snapshot_run(cfg, RunRequest())

    by = {r.name: r.export_status for r in summary.repos}
    assert by == {"clean": "EXPORTED", "leaky": "BLOCKED_SECRET"}
    assert any("gitleaks not found" in w for w in summary.warnings)
    assert summary.exit_code == 10
