"""T-1.1: discovery includes only personal repos and excludes everything else."""

from __future__ import annotations

import subprocess

from repo_snapshot.discovery import discover_repos, normalize_remote, owner_allowed


def test_given_mixed_projects_dir_when_discovering_then_only_personal_repos_are_included(
    sandbox,
):
    sandbox.make_repo("personal-one", owner="example")
    sandbox.make_repo("personal-two", owner="example")
    sandbox.make_repo("work-secret", owner="example")  # excluded by glob
    sandbox.make_repo("foreign", owner="other-org")  # remote owner not allowed
    sandbox.make_repo("forked", owner="other-org")  # not allowed but explicitly included
    (sandbox.projects / "alias").symlink_to(sandbox.projects / "work-secret")
    (sandbox.projects / "plain-dir").mkdir()
    cfg = sandbox.load(
        '[source]\nexclude_repos = ["work-*"]\nallowed_remote_owners = ["github.com/example/"]\n'
        'include_repos = ["forked"]\n'
    )

    found = discover_repos(cfg)

    assert [r.name for r in found.repos] == ["forked", "personal-one", "personal-two"]
    reasons = {e.name: e.reason for e in found.excluded}
    assert "exclude_repos" in reasons["work-secret"]
    assert "symlink" in reasons["alias"]
    assert "owner" in reasons["foreign"]
    assert reasons["plain-dir"] == "not a git repository"
    assert found.excluded_by_policy == 3


def test_given_excluded_directory_when_discovering_then_no_git_process_touches_it(sandbox):
    sandbox.make_repo("keep-me")
    sandbox.make_repo("work-private")
    cfg = sandbox.load('[source]\nexclude_repos = ["work-*"]\n')
    sandbox.reset_logs()

    discover_repos(cfg)

    assert sandbox.git_calls()  # the kept repo was inspected
    assert not any("work-private" in c for c in sandbox.git_calls())


def test_given_denied_remote_pattern_when_discovering_then_repo_is_excluded_even_if_included(
    sandbox,
):
    sandbox.make_repo("client-fork", owner="acme-corp")
    cfg = sandbox.load(
        '[source]\ndenied_remote_patterns = ["acme-corp"]\ninclude_repos = ["client-fork"]\n'
    )

    found = discover_repos(cfg)

    assert found.repos == []
    assert "denied_remote_patterns" in found.excluded[0].reason


def test_given_credentials_in_remote_when_discovering_then_url_is_stripped(sandbox):
    work = sandbox.make_repo("leaky")
    subprocess.run(
        [
            "git",
            "remote",
            "set-url",
            "origin",
            "https://user:pa55w0rd@github.com/example/leaky.git",
        ],
        cwd=work,
        check=True,
    )

    found = discover_repos(sandbox.load())

    assert found.repos[0].remote_url == "https://github.com/example/leaky.git"


def test_given_explicit_mode_when_discovering_then_only_included_names_are_considered(sandbox):
    sandbox.make_repo("one")
    sandbox.make_repo("two")
    cfg = sandbox.load('[source]\ndiscovery_mode = "explicit"\ninclude_repos = ["two"]\n')

    assert [r.name for r in discover_repos(cfg).repos] == ["two"]


def test_given_various_remote_url_forms_when_normalized_then_host_owner_repo():
    assert normalize_remote("git@github.com:Example/Repo.git") == "github.com/example/repo"
    assert normalize_remote("https://tok@github.com/example/repo.git/") == "github.com/example/repo"
    assert normalize_remote("ssh://git@host.example/o/r") == "host.example/o/r"
    assert owner_allowed("git@github.com:example/r.git", ["github.com/example/"])
    assert owner_allowed("https://github.com/example/r", ["example"])
    assert not owner_allowed("https://github.com/exampleish/r", ["github.com/example"])
    assert not owner_allowed("", ["example"])
    assert owner_allowed("", [])
