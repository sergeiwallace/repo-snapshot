"""Safe sync classification and fast-forward behaviour against real Git repos."""

from __future__ import annotations

import ast
import asyncio
import shutil
from pathlib import Path

import repo_snapshot.sync as sync_module
from repo_snapshot.sync import sync_repo

from .conftest import git, tree_digest


def run(sb, name: str, **kw):
    return asyncio.run(sync_repo(sb.projects / name, sb.load(), **kw))


def test_given_repo_behind_origin_when_synced_then_fast_forwarded_to_origin_head(sandbox):
    sandbox.make_repo("r")
    new = sandbox.push_upstream_commit("r", "new.txt", "hello\n")

    res = run(sandbox, "r")

    assert res.status == "FAST_FORWARDED"
    assert res.new_sha == new == git("rev-parse", "HEAD", cwd=sandbox.projects / "r")
    assert (sandbox.projects / "r" / "new.txt").read_text() == "hello\n"


def test_given_up_to_date_repo_when_synced_then_nothing_moves(sandbox):
    sandbox.make_repo("r")
    before = git("rev-parse", "HEAD", cwd=sandbox.projects / "r")

    res = run(sandbox, "r")

    assert res.status == "UP_TO_DATE"
    assert git("rev-parse", "HEAD", cwd=sandbox.projects / "r") == before


def test_given_dirty_and_untracked_files_when_synced_then_needs_human_and_tree_is_untouched(
    sandbox,
):
    work = sandbox.make_repo("r")
    sandbox.push_upstream_commit("r", "new.txt", "x\n")
    (work / "README.md").write_text("edited locally\n")
    (work / "scratch.txt").write_text("untracked\n")
    before, head = tree_digest(work), git("rev-parse", "HEAD", cwd=work)

    res = run(sandbox, "r")

    assert res.status == "NEEDS_HUMAN_DIRTY"
    assert "2 uncommitted" in res.detail
    assert tree_digest(work) == before and git("rev-parse", "HEAD", cwd=work) == head


def test_given_only_untracked_file_when_synced_then_still_needs_human(sandbox):
    work = sandbox.make_repo("r")
    (work / "scratch.txt").write_text("untracked\n")

    assert run(sandbox, "r").status == "NEEDS_HUMAN_DIRTY"


def test_given_local_commit_ahead_when_synced_then_ahead_local_and_nothing_pushed(sandbox):
    work = sandbox.make_repo("r")
    sandbox.commit_local("r", "local.txt", "mine\n")
    remote_head = git("rev-parse", "main", cwd=sandbox.origins / "r.git")

    res = run(sandbox, "r")

    assert res.status == "AHEAD_LOCAL"
    assert git("rev-parse", "main", cwd=sandbox.origins / "r.git") == remote_head
    assert git("log", "-1", "--format=%s", cwd=work).startswith("local change")


def test_given_diverged_history_when_synced_then_needs_human_and_head_unmoved(sandbox):
    work = sandbox.make_repo("r")
    sandbox.push_upstream_commit("r", "up.txt", "u\n")
    sandbox.commit_local("r", "local.txt", "l\n")
    head, digest = git("rev-parse", "HEAD", cwd=work), tree_digest(work)

    res = run(sandbox, "r")

    assert res.status == "NEEDS_HUMAN_DIVERGED"
    assert (res.ahead, res.behind) == (1, 1)
    assert git("rev-parse", "HEAD", cwd=work) == head and tree_digest(work) == digest


def test_given_feature_branch_checked_out_when_synced_then_branch_is_not_switched(sandbox):
    work = sandbox.make_repo("r")
    git("checkout", "-b", "feature", cwd=work)

    res = run(sandbox, "r")

    assert res.status == "NEEDS_HUMAN_NON_DEFAULT_BRANCH"
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=work) == "feature"


def test_given_detached_head_when_synced_then_needs_human(sandbox):
    work = sandbox.make_repo("r")
    git("checkout", "--detach", cwd=work)

    res = run(sandbox, "r")

    assert res.status == "NEEDS_HUMAN_NON_DEFAULT_BRANCH"
    assert "detached" in res.detail


def test_given_unreachable_origin_when_synced_then_sync_error_but_default_branch_known(sandbox):
    sandbox.make_repo("r")
    shutil.rmtree(sandbox.origins / "r.git")

    res = run(sandbox, "r")

    assert res.status == "SYNC_ERROR"
    assert "fetch failed" in res.detail
    assert res.default_branch == "main"


def test_given_classify_mode_when_origin_advanced_then_nothing_is_fetched_and_head_is_unmoved(
    sandbox,
):
    work = sandbox.make_repo("r")
    sandbox.push_upstream_commit("r", "new.txt", "x\n")
    head = git("rev-parse", "HEAD", cwd=work)
    sandbox.reset_logs()

    res = run(sandbox, "r", mode="classify")

    assert res.status == "UP_TO_DATE"  # the tracking ref is stale because nothing was fetched
    assert git("rev-parse", "HEAD", cwd=work) == head
    assert not any(c.startswith(f"-C {work} fetch") for c in sandbox.git_calls())


def test_given_sync_run_when_inspecting_git_calls_then_no_destructive_command_is_issued(sandbox):
    work = sandbox.make_repo("r")
    sandbox.push_upstream_commit("r", "n.txt", "n\n")
    sandbox.reset_logs()

    run(sandbox, "r")

    banned = {"reset", "clean", "stash", "rebase", "commit", "push", "checkout", "restore"}
    issued = {tok for call in sandbox.git_calls() for tok in call.split()}
    assert not (banned & issued), sandbox.git_calls()
    assert str(work) in " ".join(sandbox.git_calls())


def test_given_sync_module_source_when_scanned_then_no_destructive_git_verb_appears():
    tree = ast.parse(Path(sync_module.__file__).read_text())
    literals = {
        n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }
    banned = {"reset", "clean", "stash", "rebase", "commit", "push", "checkout", "restore"}
    assert not (banned & literals)
