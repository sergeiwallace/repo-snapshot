"""T-1.3 export behaviour: tracked-only, filtered, identical zip and tree, SHA-256 recorded."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import zipfile
from pathlib import Path

from repo_snapshot.discovery import RepoCandidate
from repo_snapshot.export import export_repo
from repo_snapshot.runner import RunRequest, snapshot_run
from repo_snapshot.sync import sync_repo

from .conftest import git


def tree_files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def export(sb, name: str, cfg, staging: Path):
    cand = RepoCandidate(name, sb.projects / name, "")
    sync = asyncio.run(sync_repo(cand.path, cfg, mode="classify"))
    return asyncio.run(export_repo(cand, sync, cfg, staging))


def messy_repo(sb, name="messy"):
    work = sb.make_repo(
        name,
        {
            "src/a.py": "print('a')\n",
            "docs/b.md": "# b\n",
            "build/out.txt": "generated\n",
            ".gitignore": ".venv/\n",
            "run.sh": "#!/bin/sh\necho hi\n",
        },
    )
    os.chmod(work / "run.sh", 0o755)
    git("update-index", "--chmod=+x", "run.sh", cwd=work)
    git("commit", "-m", "make run.sh executable", cwd=work)
    git("push", "origin", "main", cwd=work)
    (work / "scratch.txt").write_text("untracked scratch\n")
    (work / ".venv").mkdir()
    (work / ".venv" / "pkg.py").write_text("venv content\n")
    return work


def test_given_tracked_untracked_venv_and_excluded_glob_when_exported_then_zip_and_tree_are_identical_tracked_only(
    sandbox, tmp_path
):
    messy_repo(sandbox)
    cfg = sandbox.load('[export]\nexclude_paths = ["build/**"]\n')

    out = export(sandbox, "messy", cfg, tmp_path / "stage")

    snap = tmp_path / "stage" / "snapshot"
    tree = tree_files(snap / "repos" / "messy")
    assert sorted(tree) == [".gitignore", "docs/b.md", "run.sh", "src/a.py"]
    with zipfile.ZipFile(snap / "zips" / "messy.zip") as zf:
        assert sorted(zf.namelist()) == sorted(tree)
        assert {n: zf.read(n) for n in zf.namelist()} == tree
    zip_bytes = (snap / "zips" / "messy.zip").read_bytes()
    assert out.status == "EXPORTED"
    assert out.zip_sha256 == hashlib.sha256(zip_bytes).hexdigest()
    assert out.excluded_files == 1  # build/out.txt
    assert out.commit_sha == git("rev-parse", "HEAD", cwd=sandbox.projects / "messy")
    assert not (tmp_path / "stage" / "work").exists() or not any(
        (tmp_path / "stage" / "work").iterdir()
    )


def test_given_same_commit_when_exported_twice_then_zip_sha256_is_identical(sandbox, tmp_path):
    messy_repo(sandbox)
    cfg = sandbox.load()

    a = export(sandbox, "messy", cfg, tmp_path / "one")
    b = export(sandbox, "messy", cfg, tmp_path / "two")

    assert a.zip_sha256 == b.zip_sha256


def test_given_executable_file_when_exported_then_mode_is_preserved_in_tree_and_zip(
    sandbox, tmp_path
):
    messy_repo(sandbox)
    cfg = sandbox.load()
    export(sandbox, "messy", cfg, tmp_path / "stage")

    snap = tmp_path / "stage" / "snapshot"
    assert os.access(snap / "repos" / "messy" / "run.sh", os.X_OK)
    with zipfile.ZipFile(snap / "zips" / "messy.zip") as zf:
        assert (zf.getinfo("run.sh").external_attr >> 16) & 0o111


def test_given_tracked_symlink_when_exported_then_it_is_skipped_and_counted_excluded(
    sandbox, tmp_path
):
    work = sandbox.make_repo("linked", {"real.txt": "x\n"})
    (work / "alias.txt").symlink_to("real.txt")
    (work / "escape").symlink_to("/etc/passwd")
    git("add", "-A", cwd=work)
    git("commit", "-m", "add symlinks", cwd=work)
    git("push", "origin", "main", cwd=work)
    cfg = sandbox.load()

    out = export(sandbox, "linked", cfg, tmp_path / "stage")

    assert sorted(tree_files(tmp_path / "stage" / "snapshot" / "repos" / "linked")) == ["real.txt"]
    assert out.excluded_files == 2


def test_given_default_exclusions_when_tracked_env_file_exported_then_it_never_reaches_output(
    sandbox, tmp_path
):
    sandbox.make_repo("envy", {"app.py": "x=1\n", ".env": "TOKEN=abc\n", "keys/server.pem": "p\n"})
    cfg = sandbox.load()

    out = export(sandbox, "envy", cfg, tmp_path / "stage")

    assert sorted(tree_files(tmp_path / "stage" / "snapshot" / "repos" / "envy")) == ["app.py"]
    assert out.excluded_files == 2


def test_given_repo_with_missing_ref_when_exported_then_failure_is_recorded_and_nothing_staged(
    sandbox, tmp_path
):
    work = sandbox.make_repo("broken")
    git("update-ref", "-d", "refs/remotes/origin/main", cwd=work)
    git("update-ref", "-d", "refs/remotes/origin/HEAD", cwd=work)
    cfg = sandbox.load('[export]\nref_policy = "remote_only"\n')

    out = export(sandbox, "broken", cfg, tmp_path / "stage")

    assert out.status == "FAILED"
    assert "remote-tracking ref" in (out.error or "")
    assert not (tmp_path / "stage" / "snapshot" / "zips" / "broken.zip").exists()


def test_given_ahead_local_repo_when_exported_with_default_policy_then_local_head_is_exported(
    sandbox, tmp_path
):
    sandbox.make_repo("ahead")
    sandbox.commit_local("ahead", "local-only.txt", "mine\n")
    cfg = sandbox.load()

    out = export(sandbox, "ahead", cfg, tmp_path / "stage")

    tree = tree_files(tmp_path / "stage" / "snapshot" / "repos" / "ahead")
    assert "local-only.txt" in tree
    assert out.ref_label.startswith("HEAD")


def test_given_dirty_repo_when_exported_then_committed_remote_ref_is_archived_not_working_bytes(
    sandbox, tmp_path
):
    work = sandbox.make_repo("dirty")
    (work / "README.md").write_text("DIRTY EDIT\n")
    cfg = sandbox.load()

    out = export(sandbox, "dirty", cfg, tmp_path / "stage")

    tree = tree_files(tmp_path / "stage" / "snapshot" / "repos" / "dirty")
    assert tree["README.md"] == b"# dirty\n"
    assert out.ref_label == "origin/main"


def test_given_full_run_when_manifest_written_then_zip_sha256_matches_in_markdown_and_json(
    sandbox,
):
    messy_repo(sandbox)
    cfg = sandbox.load('[export]\nexclude_paths = ["build/**"]\n')

    summary = snapshot_run(cfg, RunRequest())

    snap_dir = next(p for p in sandbox.projects_drive.iterdir() if p.name.startswith("snapshot-"))
    manifest_json = json.loads((snap_dir / "manifest.json").read_text())
    uploaded_zip = (snap_dir / "zips" / "messy.zip").read_bytes()
    expected = hashlib.sha256(uploaded_zip).hexdigest()
    assert summary.fatal_error is None
    assert summary.repos[0].sync_status == "NEEDS_HUMAN_DIRTY"  # untracked scratch file
    assert summary.exit_code == 10
    assert manifest_json["repos"][0]["zip_sha256"] == expected
    assert expected in (snap_dir / "MANIFEST.md").read_text()
    header = [
        ln for ln in (snap_dir / "MANIFEST.md").read_text().splitlines() if ln.startswith("| Repo")
    ]
    assert "Zip SHA-256" in header[0] and "Sync Status" in header[0]
