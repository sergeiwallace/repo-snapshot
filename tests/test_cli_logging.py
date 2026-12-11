"""T-1.5 CLI behaviour: log files, redaction, summary, fast --help, exit codes, plugins."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

LOG_RE = re.compile(r"repo-snapshot-run-(\d+)-(\d{8}T\d{6}Z)\.log$")


def logs_in(sb) -> list[Path]:
    return sorted((sb.home / ".logs" / "repo-snapshot").rglob("*.log"))


def test_given_run_when_executed_then_trace_log_is_written_private_indexed_and_summary_printed(
    sandbox,
):
    sandbox.make_repo("alpha")
    sandbox.make_repo("beta")
    cfg = sandbox.write_config()

    res = sandbox.cli("run", "--config", str(cfg))

    assert res.returncode == 0, res.stderr
    (log,) = logs_in(sandbox)
    m = LOG_RE.search(log.name)
    assert m and re.search(r"/\d{4}/\d{2}/\d{2}/", str(log))
    assert log.stat().st_mode & 0o777 == 0o600
    text = log.read_text()
    assert re.search(r"\[trace\s*\] exported", text)  # trace-level events reach the file
    assert "run_summary" in text and "repo=alpha" in text
    root = sandbox.home / ".logs" / "repo-snapshot"
    index = [json.loads(ln) for ln in (root / ".runs.jsonl").read_text().splitlines()]
    assert index[-1]["path"] == str(log) and index[-1]["pid"] == int(m.group(1))
    assert {"run_id", "path", "created_at", "pid", "ext", "schema_version"} <= set(index[-1])
    assert (root / "latest").read_text().strip() == str(log)
    assert "repo-snapshot summary: exit 0 (success)" in res.stdout
    assert f"log      : {log}" in res.stdout
    assert "alpha" in res.stdout and "beta" in res.stdout


def test_given_secret_env_value_in_a_remote_error_when_run_then_it_is_redacted_everywhere(
    sandbox, monkeypatch
):
    token = "tok_live_" + "ab12" * 6
    sandbox.make_repo("alpha")
    monkeypatch.setenv("SERVICE_API_TOKEN", token)
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "lsd")
    monkeypatch.setenv("FAKE_RCLONE_STDERR_EXTRA", f"debug: auth header was {token}")
    cfg = sandbox.write_config()

    res = sandbox.cli("run", "--config", str(cfg))

    assert res.returncode == 3
    (log,) = logs_in(sandbox)
    for text in (log.read_text(), res.stdout, res.stderr):
        assert token not in text
    assert "[REDACTED]" in log.read_text()


def test_given_help_when_invoked_then_it_is_fast_and_never_imports_the_mcp_sdk(sandbox):
    probe = (
        "import sys\n"
        "from repo_snapshot.cli import main\n"
        "sys.argv = ['repo-snapshot', '--help']\n"
        "try:\n    main()\n"
        "except SystemExit:\n    pass\n"
        "print('MCP_LOADED=' + str(any(m == 'mcp' or m.startswith('mcp.') for m in sys.modules)))\n"
        "print('PYDANTIC_LOADED=' + str('pydantic' in sys.modules))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, env=dict(os.environ)
    )
    assert "MCP_LOADED=False" in res.stdout and "PYDANTIC_LOADED=False" in res.stdout

    timings = []
    for _ in range(7):
        t0 = time.perf_counter()
        subprocess.run(
            [sys.executable, "-m", "repo_snapshot.cli", "--help"],
            capture_output=True,
            env=dict(os.environ),
            check=True,
        )
        timings.append(time.perf_counter() - t0)
    assert min(timings) < 0.3, timings


def test_given_version_when_invoked_then_prints_and_creates_nothing_and_ignores_config(sandbox):
    garbage = sandbox.root / "garbage.toml"
    garbage.write_text("= = broken")
    before = sorted(sandbox.home.rglob("*"))

    res = subprocess.run(
        [sys.executable, "-m", "repo_snapshot.cli", "--version"],
        capture_output=True,
        text=True,
        env={**os.environ, "REPO_SNAPSHOT_CONFIG": str(garbage)},
    )

    assert res.returncode == 0 and re.fullmatch(r"repo-snapshot \d+\.\d+\.\d+\n", res.stdout)
    assert sorted(sandbox.home.rglob("*")) == before


def test_given_json_flag_when_run_then_stdout_is_pure_json_and_logs_stay_on_stderr(sandbox):
    sandbox.make_repo("alpha")
    cfg = sandbox.write_config('[logging.console]\nstream = "stdout"\n')

    res = sandbox.cli("run", "--config", str(cfg), "--json")

    doc = json.loads(res.stdout)
    assert doc["exit_code"] == 0 and doc["counts"]["exported"] == 1
    assert "repo_done" in res.stderr


def test_given_partial_failure_when_run_then_cli_exit_code_is_10(sandbox):
    work = sandbox.make_repo("alpha")
    (work / "scratch.txt").write_text("x")
    cfg = sandbox.write_config()

    res = sandbox.cli("run", "--config", str(cfg))

    assert res.returncode == 10
    assert "NEEDS_HUMAN_DIRTY" in res.stdout


def test_given_bad_usage_when_run_then_exit_code_is_2(sandbox):
    assert sandbox.cli("run", "--no-such-flag").returncode == 2
    res = sandbox.cli("export", "--no-upload")
    assert res.returncode == 2 and "--output-dir" in res.stderr


def test_given_dry_run_when_run_then_log_exists_but_no_last_run_and_no_drive_writes(sandbox):
    sandbox.make_repo("alpha")
    cfg = sandbox.write_config()

    res = sandbox.cli("run", "--config", str(cfg), "--dry-run")

    assert res.returncode == 0 and "[dry run]" in res.stdout and "PLANNED" in res.stdout
    assert len(logs_in(sandbox)) == 1
    assert not (sandbox.state_dir / "last-run.json").exists()
    assert list(sandbox.projects_drive.iterdir()) == []


def test_given_export_no_upload_when_run_then_snapshot_is_staged_locally_without_remote_writes(
    sandbox, tmp_path
):
    sandbox.make_repo("alpha")
    cfg = sandbox.write_config()
    out = tmp_path / "staged"
    sandbox.reset_logs()

    res = sandbox.cli(
        "export", "--config", str(cfg), "--no-upload", "--output-dir", str(out), "--json"
    )

    assert res.returncode == 0, res.stderr
    assert (out / "snapshot" / "zips" / "alpha.zip").exists()
    assert (out / "snapshot" / "MANIFEST.md").exists()
    assert not (out / "work").exists()
    assert sandbox.rclone_calls() == []


def test_given_old_logs_when_pruned_then_oldest_indexed_files_go_and_newest_is_kept(sandbox):
    sandbox.make_repo("alpha")
    cfg = sandbox.write_config(
        '[logging.retention]\nmax_total_size = "1B"\nkeep_newest = 1\ncheck_frequency = "1 week"\n'
    )
    runs = [
        sandbox.cli("run", "--config", str(cfg), "--skip-sync", "--json", check=True)
        for _ in range(3)
    ]
    logs = [Path(json.loads(run.stdout)["log_path"]) for run in runs]
    assert set(logs_in(sandbox)) == set(logs) and len(logs) == 3

    dry = sandbox.cli("logs", "prune", "--config", str(cfg), "--dry-run")
    assert len(logs_in(sandbox)) == 3 and "would delete" in dry.stdout
    res = sandbox.cli("logs", "prune", "--config", str(cfg))

    after = logs_in(sandbox)
    assert res.returncode == 0 and after == logs[-1:]
    latest = sandbox.cli("logs", "path", "--config", str(cfg), "--latest")
    assert latest.stdout.strip() == str(logs[-1])


def test_given_status_and_doctor_when_run_then_report_json_with_expected_fields(sandbox):
    sandbox.make_repo("alpha")
    cfg = sandbox.write_config()
    sandbox.cli("run", "--config", str(cfg), check=True)

    status = json.loads(sandbox.cli("status", "--config", str(cfg), "--json").stdout)
    doctor = sandbox.cli("doctor", "--config", str(cfg), "--json")
    report = json.loads(doctor.stdout)

    assert status["last_run"]["exit_code"] == 0 and status["lock_held"] is False
    assert status["latest_remote"]["Active snapshot folder"].startswith("`snapshot-")
    names = {c["name"]: c for c in report["checks"]}
    assert doctor.returncode == 0 and report["ok"]
    assert (
        names["git"]["status"] == names["rclone"]["status"] == names["gitleaks"]["status"] == "ok"
    )
    assert names["remote"]["status"] == "ok" and "GiB free" in names["remote_space"]["detail"]
    assert names["rclone_client_id"]["status"] == "warn"


def test_given_no_rclone_when_doctor_then_exit_3_and_names_the_missing_tool(sandbox):
    (sandbox.bin / "rclone").unlink()
    cfg = sandbox.write_config()

    res = sandbox.cli("doctor", "--config", str(cfg), "--json")

    report = json.loads(res.stdout)
    assert res.returncode == 3 and not report["ok"]
    assert {c["name"]: c["status"] for c in report["checks"]}["rclone"] == "fail"


def test_given_unknown_plugin_host_when_generate_then_exit_78_and_nothing_written(
    sandbox, tmp_path
):
    out = tmp_path / "plugin-out"

    res = sandbox.cli("plugin", "generate", "--host", "emacs", "--out", str(out))

    assert res.returncode == 78 and "emacs" in res.stderr
    assert not out.exists()


def test_given_each_host_when_generate_then_thin_manifests_launch_the_installed_cli(
    sandbox, tmp_path
):
    for host in ("claude", "codex", "agy"):
        out = tmp_path / host
        res = sandbox.cli("plugin", "generate", "--host", host, "--out", str(out))
        assert res.returncode == 0, res.stderr
        assert (out / "skills" / "repo-snapshot" / "SKILL.md").is_file()
        assert not (out / "bin").exists()
        assert not any(p.is_symlink() for p in out.rglob("*"))

    mcp = json.loads((tmp_path / "claude" / ".mcp.json").read_text())
    assert mcp["mcpServers"]["repo-snapshot"]["args"] == ["mcp", "serve", "--transport", "stdio"]
    manifest = json.loads((tmp_path / "claude" / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == "repo-snapshot" and re.fullmatch(
        r"\d+\.\d+\.\d+", manifest["version"]
    )
    codex = (tmp_path / "codex" / "mcp-server.toml.example").read_text()
    assert "[mcp_servers.repo-snapshot]" in codex and '"mcp", "serve"' in codex
    assert (tmp_path / "agy" / "mcp.json").is_file()
