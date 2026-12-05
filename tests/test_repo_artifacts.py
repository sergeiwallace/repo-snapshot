"""Repository hygiene (T-1.6) and drift guards between canonical templates and shipped copies."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from repo_snapshot import __version__
from repo_snapshot.plugin_gen import plan_files

ROOT = Path(__file__).resolve().parents[1]
HYGIENE = ROOT / "scripts" / "oss_hygiene.py"
pytestmark = pytest.mark.skipif(
    not (ROOT / ".git").exists(), reason="needs a Git checkout (not an sdist)"
)


def hygiene(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(HYGIENE), str(root)], capture_output=True, text=True)


def tiny_repo(tmp_path: Path, name: str, text: str) -> Path:
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / name).write_text(text)
    subprocess.run(["git", "-C", str(repo), "add", name], check=True)
    return repo


def test_given_this_repository_when_hygiene_runs_then_zero_findings():
    res = hygiene(ROOT)

    assert res.returncode == 0, res.stdout
    assert "0 finding(s)" in res.stdout


@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("internal tracker id", "see " + "AI" + "H-abc123 for details\n"),
        ("internal tracker id", "ticket " + "S" + "W-12\n"),
        ("internal tracker id", "bug " + "D" + "ED-7x\n"),
        ("private host or session name", "runs on " + "fw" + "-lnx only\n"),
        ("private host or session name", "session " + "aih" + "-fw-someone\n"),
        ("private host or session name", "thanks " + "serg" + "ei\n"),
        ("personal path", "cp x /home/" + "alice/projects/y\n"),
        ("personal path", "cp x /Users/" + "bob/Documents\n"),
    ],
)
def test_given_tracked_file_with_private_string_when_hygiene_runs_then_it_fails_naming_it(
    tmp_path, label, text
):
    repo = tiny_repo(tmp_path, "notes.md", text)

    res = hygiene(repo)

    assert res.returncode == 1
    assert f"notes.md:1: {label}" in res.stdout


def test_given_synthetic_placeholders_when_hygiene_runs_then_it_passes(tmp_path):
    repo = tiny_repo(
        tmp_path,
        "ok.md",
        "path /home/"
        + "user/projects and /Users/"
        + "example/x, "
        + "owner example, TOKEN-1 and AIHX\n",
    )

    assert hygiene(repo).returncode == 0


def test_given_the_projects_own_github_url_when_hygiene_runs_then_it_passes(tmp_path):
    url = "https://github.com/" + "serg" + "eiwallace/repo-snapshot/issues"
    repo = tiny_repo(tmp_path, "ok.md", f'Issues = "{url}"\n')

    assert hygiene(repo).returncode == 0


def test_given_untracked_but_not_ignored_file_when_hygiene_runs_then_it_is_still_scanned(tmp_path):
    repo = tiny_repo(tmp_path, "ok.md", "clean\n")
    (repo / "later.md").write_text("ticket " + "AI" + "H-9\n")

    assert hygiene(repo).returncode == 1


def test_given_packaged_templates_when_compared_to_repo_copies_then_they_are_identical():
    pairs = {
        ROOT / "config" / "repo-snapshot.template.toml": ROOT
        / "src"
        / "repo_snapshot"
        / "defaults"
        / "repo-snapshot.template.toml",
        ROOT / "plugins" / "codex" / "mcp-server.toml.example": ROOT
        / "src"
        / "repo_snapshot"
        / "defaults"
        / "plugins"
        / "codex"
        / "mcp-server.toml.example",
    }
    for copy, canonical in pairs.items():
        assert copy.read_bytes() == canonical.read_bytes(), f"{copy} drifted from {canonical}"


def test_given_generated_claude_plugin_when_compared_to_checked_in_copy_then_identical():
    expected = plan_files("claude")
    base = ROOT / "plugins" / "claude"
    actual = {
        p.relative_to(base).as_posix(): p.read_bytes() for p in base.rglob("*") if p.is_file()
    }

    assert actual == expected, (
        "run: repo-snapshot plugin generate --host claude --out plugins/claude"
    )


def test_given_portable_skill_when_compared_to_generated_copy_then_identical():
    generated = {
        k.removeprefix("skills/repo-snapshot/"): v
        for k, v in plan_files("codex").items()
        if k.startswith("skills/repo-snapshot/")
    }
    base = ROOT / "skills" / "repo-snapshot"
    actual = {
        p.relative_to(base).as_posix(): p.read_bytes() for p in base.rglob("*") if p.is_file()
    }

    assert actual == generated
    assert actual["SKILL.md"].startswith(b"---\nname: repo-snapshot\n")


def test_given_plugin_manifest_when_read_then_version_tracks_the_package():
    import json

    manifest = json.loads(
        (ROOT / "plugins" / "claude" / ".claude-plugin" / "plugin.json").read_text()
    )

    assert manifest["version"] == __version__
