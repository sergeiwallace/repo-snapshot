"""T-1.1 configuration acceptance criteria: strict validation, exit 78, layering."""

from __future__ import annotations

import json

import pytest

from repo_snapshot._foundation import ConfigError
from repo_snapshot.config import dump_toml, load_config, path_glob_regex


def test_given_unknown_key_when_run_then_exit_78_names_key_and_makes_no_git_or_remote_calls(
    sandbox,
):
    sandbox.make_repo("alpha")
    sandbox.config_path.write_text(
        f'schema_version = 1\n[source]\nprojects_dir = "{sandbox.projects}"\nbogus_key = 1\n'
    )
    sandbox.reset_logs()

    res = sandbox.cli("run", "--config", str(sandbox.config_path))

    assert res.returncode == 78
    assert "source.bogus_key" in res.stderr
    assert sandbox.git_calls() == []
    assert sandbox.rclone_calls() == []


def test_given_invalid_glob_when_run_then_exit_78_names_key_and_makes_no_calls(sandbox):
    sandbox.config_path.write_text(
        f'schema_version = 1\n[source]\nprojects_dir = "{sandbox.projects}"\n'
        'exclude_repos = ["[unterminated"]\n'
    )
    sandbox.reset_logs()

    res = sandbox.cli("run", "--config", str(sandbox.config_path))

    assert res.returncode == 78
    assert "source.exclude_repos" in res.stderr
    assert sandbox.git_calls() == [] and sandbox.rclone_calls() == []


def test_given_malformed_toml_when_run_then_exit_78(sandbox):
    sandbox.config_path.write_text("this is = = not toml")

    res = sandbox.cli("run", "--config", str(sandbox.config_path))

    assert res.returncode == 78
    assert "malformed TOML" in res.stderr


def test_given_missing_config_file_when_run_then_exit_78(sandbox):
    res = sandbox.cli("run", "--config", str(sandbox.root / "nope.toml"))

    assert res.returncode == 78
    assert "not found" in res.stderr


def test_given_config_in_every_layer_when_loaded_then_highest_precedence_wins(sandbox):
    user = sandbox.home / ".config" / "repo-snapshot" / "config.toml"
    user.parent.mkdir(parents=True)
    user.write_text('[execution]\nmax_workers = 2\nnice = 5\n[remote]\nroot_path = "FromUser"\n')
    explicit = sandbox.root / "explicit.toml"
    explicit.write_text("[execution]\nmax_workers = 3\n")
    env = {"REPO_SNAPSHOT_EXECUTION__MAX_WORKERS": "6"}

    plain = load_config(explicit, env={})
    with_env = load_config(explicit, env=env)
    with_flag = load_config(explicit, env=env, overrides=["execution.max_workers=7"])

    assert plain.execution.max_workers == 3  # explicit beats user (2)
    assert plain.execution.nice == 5  # user beats package default (19)
    assert plain.remote.root_path == "FromUser"
    assert with_env.execution.max_workers == 6  # env beats explicit
    assert with_flag.execution.max_workers == 7  # --set beats env


def test_given_machine_defaults_with_non_logging_keys_when_loaded_then_only_logging_applies(
    sandbox,
):
    machine = sandbox.home / ".local" / "state" / "aicli-foundation" / "machine-defaults.toml"
    machine.parent.mkdir(parents=True)
    machine.write_text('[logging.console]\nlevel = "debug"\n[execution]\nmax_workers = 9\n')

    cfg = load_config(None, env={})

    assert cfg.logging.console.level == "debug"
    assert cfg.execution.max_workers == 4


def test_given_invalid_value_when_loaded_then_error_names_key_and_source_layer(sandbox):
    sandbox.config_path.write_text("[execution]\nmax_workers = 0\n")

    with pytest.raises(ConfigError) as err:
        load_config(sandbox.config_path, env={})

    assert err.value.key == "execution.max_workers"
    assert str(sandbox.config_path) in str(err.value)


def test_given_config_show_effective_when_run_then_output_round_trips_as_toml(sandbox):
    import tomllib

    res = sandbox.cli(
        "config",
        "show",
        "--config",
        str(sandbox.write_config()),
        "--set",
        "execution.max_workers=2",
        "--effective",
    )

    assert res.returncode == 0, res.stderr
    shown = tomllib.loads(res.stdout)
    assert shown["execution"]["max_workers"] == 2
    assert shown["secret_scan"]["on_finding"] == "fail_repo"


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        (".git/**", ".git/config", True),
        (".git/**", "src/.git/config", False),
        ("**/.env", "a/b/.env", True),
        ("**/.env", ".env", True),
        ("**/.env.*", "svc/.env.local", True),
        ("**/*.pem", "keys/server.pem", True),
        ("node_modules/**", "node_modules/x/y.js", True),
        ("*.md", "docs/readme.md", False),
        ("work-*", "work-alpha", True),
    ],
)
def test_given_glob_when_matched_then_star_never_crosses_slash_and_double_star_does(
    pattern, path, expected
):
    assert bool(path_glob_regex(pattern).fullmatch(path)) is expected


def test_given_dumped_toml_when_reloaded_then_equal(sandbox):
    import tomllib

    cfg = sandbox.load()
    again = tomllib.loads(dump_toml(json.loads(cfg.model_dump_json())))
    assert again["export"]["exclude_paths"] == cfg.export.exclude_paths
