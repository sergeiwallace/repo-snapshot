"""T-1.6 outside-checkout wheel end-to-end: build, install in a fresh venv, run for real."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UV = shutil.which("uv")  # resolved now: the sandbox fixture later narrows PATH
pytestmark = [
    pytest.mark.wheel,
    pytest.mark.skipif(UV is None, reason="uv is required to build the wheel"),
    pytest.mark.skipif(not (ROOT / "pyproject.toml").exists(), reason="needs the source checkout"),
]


def uv(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run uv preferring the local cache, then the network (build deps, wheels)."""
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    last = None
    for extra in (["--offline"], []):
        last = subprocess.run(
            [UV, *args, *extra], cwd=cwd, capture_output=True, text=True, env=env, timeout=600
        )
        if last.returncode == 0:
            return last
    raise AssertionError(f"uv {args} failed:\n{last.stdout}\n{last.stderr}")


@pytest.fixture(scope="module")
def installed(tmp_path_factory) -> Path:
    work = tmp_path_factory.mktemp("wheel-e2e")  # outside the checkout
    dist = work / "dist"
    uv("build", "--wheel", "--out-dir", str(dist), str(ROOT), cwd=work)
    (wheel,) = dist.glob("repo_snapshot-*.whl")
    venv = work / "venv"
    uv("venv", str(venv), cwd=work)
    uv("pip", "install", "--python", str(venv / "bin" / "python"), str(wheel), cwd=work)
    return venv


def run(venv: Path, sandbox, *args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(venv / "bin" / "repo-snapshot"), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        timeout=300,
    )


def test_given_built_wheel_in_fresh_venv_when_run_end_to_end_then_version_doctor_and_full_run_work(
    installed, sandbox, tmp_path
):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    sandbox.make_repo("alpha")
    sandbox.make_repo("beta", {"src/app.py": "print('hi')\n"})
    cfg = sandbox.write_config()
    py = str(installed / "bin" / "python")

    where = subprocess.run(
        [py, "-c", "import repo_snapshot, sys; print(repo_snapshot.__file__)"],
        capture_output=True,
        text=True,
        cwd=outside,
        check=True,
    ).stdout.strip()
    packages = subprocess.run(
        [UV, "pip", "list", "--python", py], capture_output=True, text=True, check=True
    ).stdout.lower()
    version = run(installed, sandbox, "--version", cwd=outside)
    doctor = run(installed, sandbox, "doctor", "--config", str(cfg), cwd=outside)
    full = run(installed, sandbox, "run", "--config", str(cfg), "--json", cwd=outside)

    assert str(installed) in where and str(ROOT) not in where  # not the checkout
    assert "ai-harness" not in packages and "ai-chassis" not in packages
    assert version.stdout.startswith("repo-snapshot 0.1.") and version.returncode == 0
    assert doctor.returncode == 0, doctor.stdout + doctor.stderr
    assert full.returncode == 0, full.stdout + full.stderr
    summary = json.loads(full.stdout)
    assert summary["counts"]["exported"] == 2 and summary["exit_code"] == 0
    snap = sandbox.projects_drive / summary["snapshot_name"]
    assert (snap / "zips" / "beta.zip").exists()
    assert (snap / "repos" / "beta" / "src" / "app.py").read_text() == "print('hi')\n"
    assert (snap / ".repo-snapshot-managed").exists()
    assert (sandbox.projects_drive / "LATEST_SNAPSHOT.md").exists()


def test_given_installed_wheel_when_generating_plugins_and_calling_tools_then_packaged_data_is_present(
    installed, sandbox, tmp_path
):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    cfg = sandbox.write_config()

    plugin = run(
        installed,
        sandbox,
        "plugin",
        "generate",
        "--host",
        "claude",
        "--out",
        str(tmp_path / "plug"),
        cwd=outside,
    )
    show = run(installed, sandbox, "config", "show", "--config", str(cfg), cwd=outside)
    call = run(
        installed, sandbox, "mcp", "call", "snapshot_status", "--config", str(cfg), cwd=outside
    )

    assert plugin.returncode == 0, plugin.stderr
    assert (tmp_path / "plug" / ".claude-plugin" / "plugin.json").is_file()
    assert (tmp_path / "plug" / "skills" / "repo-snapshot" / "SKILL.md").is_file()
    assert show.returncode == 0 and "[secret_scan]" in show.stdout
    assert call.returncode == 0 and json.loads(call.stdout)["ok"] is True  # no MCP SDK needed
