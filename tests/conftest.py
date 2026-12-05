"""Shared fixtures: an isolated HOME, real temporary Git repos, a recording fake rclone."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

FAKES = Path(__file__).parent / "fakes"


def git(*args: str, cwd: Path | str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def tree_digest(path: Path) -> str:
    """Hash every file under ``path`` (excluding ``.git``) by relative name and bytes."""
    h = hashlib.sha256()
    for p in sorted(path.rglob("*")):
        rel = p.relative_to(path)
        if ".git" in rel.parts or not p.is_file():
            continue
        h.update(rel.as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


class Sandbox:
    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.projects = root / "projects"
        self.origins = root / "origins"
        self.drive = root / "drive"
        self.bin = root / "bin"
        self.rclone_log = root / "rclone-calls.jsonl"
        self.config_path = root / "config.toml"
        self.state_dir = self.home / "state"
        for d in (
            self.home,
            self.projects,
            self.origins,
            self.bin,
            self.drive / "gdrive" / "Projects",
        ):
            d.mkdir(parents=True, exist_ok=True)
        self.git_log = root / "git-calls.log"
        real_git = shutil.which("git")
        shim = self.bin / "git"
        shim.write_text(
            f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{self.git_log}"\nexec "{real_git}" "$@"\n'
        )
        shim.chmod(0o755)
        nice = shutil.which("nice")
        if nice:
            (self.bin / "nice").symlink_to(nice)
        self._write_wrapper("rclone", FAKES / "fake_rclone.py")
        self._write_wrapper("gitleaks", FAKES / "fake_gitleaks.py")

    def _write_wrapper(self, name: str, script: Path) -> None:
        wrapper = self.bin / name
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        wrapper.chmod(0o755)

    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_STATE_HOME": str(self.home / ".local" / "state"),
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "PATH": str(self.bin),  # only the shims: a removed tool is truly absent
            "FAKE_RCLONE_ROOT": str(self.drive),
            "FAKE_RCLONE_LOG": str(self.rclone_log),
        }

    # -- git repos ---------------------------------------------------------
    def make_repo(
        self, name: str, files: dict[str, str] | None = None, owner: str = "example"
    ) -> Path:
        """Create ``origins/<name>.git`` (bare) and ``projects/<name>`` (working clone)."""
        bare = self.origins / f"{name}.git"
        work = self.projects / name
        git("init", "--bare", "-b", "main", str(bare), cwd=self.root)
        git("init", "-b", "main", str(work), cwd=self.root)
        for key, value in (("user.name", "Test"), ("user.email", "test@example.com")):
            git("config", key, value, cwd=work)
        for rel, text in (files or {"README.md": f"# {name}\n"}).items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(text)
        git("add", "-A", cwd=work)
        git("commit", "-m", f"initial commit of {name}", cwd=work)
        url = f"https://github.com/{owner}/{name}.git"
        git("remote", "add", "origin", url, cwd=work)
        git("config", f"url.{bare}.insteadOf", url, cwd=work)
        git("push", "-u", "origin", "main", cwd=work)
        git("remote", "set-head", "origin", "main", cwd=work)
        return work

    def push_upstream_commit(self, name: str, rel: str, text: str) -> str:
        """Commit ``rel`` to origin through a separate clone; return the new sha."""
        clone = self.origins / "clones" / name
        if not clone.exists():
            git("clone", str(self.origins / f"{name}.git"), str(clone), cwd=self.root)
            for key, value in (("user.name", "Other"), ("user.email", "other@example.com")):
                git("config", key, value, cwd=clone)
        git("pull", "--ff-only", cwd=clone)
        (clone / rel).parent.mkdir(parents=True, exist_ok=True)
        (clone / rel).write_text(text)
        git("add", "-A", cwd=clone)
        git("commit", "-m", f"upstream change to {rel}", cwd=clone)
        git("push", "origin", "main", cwd=clone)
        return git("rev-parse", "HEAD", cwd=clone)

    def commit_local(self, name: str, rel: str, text: str) -> None:
        work = self.projects / name
        (work / rel).write_text(text)
        git("add", "-A", cwd=work)
        git("commit", "-m", f"local change to {rel}", cwd=work)

    # -- config ------------------------------------------------------------
    def write_config(self, extra: str = "") -> Path:
        """Write a sandbox config; ``extra`` is TOML deep-merged over the sandbox defaults."""
        import tomllib

        from repo_snapshot.config import dump_toml

        base = {
            "schema_version": 1,
            "source": {"projects_dir": str(self.projects), "exclude_repos": ["tmp-*"]},
            "export": {"min_local_free_mib": 1},
            "remote": {
                "remote_name": "gdrive",
                "root_path": "Projects",
                "timestamp_timezone": "utc",
            },
            "execution": {"state_dir": str(self.state_dir), "max_workers": 4},
        }

        def merge(dst: dict, src: dict) -> None:
            for k, v in src.items():
                if isinstance(v, dict) and isinstance(dst.get(k), dict):
                    merge(dst[k], v)
                else:
                    dst[k] = v

        merge(base, tomllib.loads(extra))
        self.config_path.write_text(dump_toml(base))
        return self.config_path

    def load(self, extra: str = ""):
        from repo_snapshot.config import load_config

        return load_config(self.write_config(extra), env={})

    # -- fake drive --------------------------------------------------------
    @property
    def projects_drive(self) -> Path:
        return self.drive / "gdrive" / "Projects"

    def git_calls(self) -> list[str]:
        return self.git_log.read_text().splitlines() if self.git_log.exists() else []

    def reset_logs(self) -> None:
        for log in (self.git_log, self.rclone_log):
            log.unlink(missing_ok=True)

    def cli(self, *args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
        """Run the real CLI as a subprocess with the sandbox environment."""
        res = subprocess.run(
            [sys.executable, "-m", "repo_snapshot.cli", *args],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            cwd=self.root,
            timeout=300,
        )
        if check and res.returncode:
            raise AssertionError(f"exit {res.returncode}\n{res.stdout}\n{res.stderr}")
        return res

    def rclone_calls(self) -> list[list[str]]:
        if not self.rclone_log.exists():
            return []
        records = [json.loads(ln) for ln in self.rclone_log.read_text().splitlines()]
        return [r["argv"] for r in records if "argv" in r]

    def rclone_transfers(self) -> list[list[str]]:
        """One list per ``copy``/``sync`` call: the files whose content actually moved."""
        if not self.rclone_log.exists():
            return []
        records = [json.loads(ln) for ln in self.rclone_log.read_text().splitlines()]
        return [r["transferred"] for r in records if "transferred" in r]

    def calls_of(self, command: str) -> list[list[str]]:
        return [c for c in self.rclone_calls() if c and c[0] == command]

    def seed_snapshot(
        self, where: str, name: str, *, managed: bool = True, total_bytes: int = 1000
    ) -> Path:
        d = self.projects_drive / where / name if where else self.projects_drive / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "MANIFEST.md").write_text("# seeded\n")
        (d / "manifest.json").write_text(json.dumps({"totals": {"total_bytes": total_bytes}}))
        if managed:
            (d / ".repo-snapshot-managed").write_text("{}")
        return d


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    sb = Sandbox(tmp_path)
    (sb.home / ".gitconfig").write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n"
    )
    for key in [k for k in os.environ if k.startswith("REPO_SNAPSHOT_")]:
        monkeypatch.delenv(key)
    for key, value in sb.env().items():
        monkeypatch.setenv(key, value)
    return sb
