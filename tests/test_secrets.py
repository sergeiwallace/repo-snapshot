"""T-1.3 secret pre-flight: filename guard and gitleaks layer, fail_repo vs fail_run."""

from __future__ import annotations

import hashlib
import json
import zipfile

import pytest

from repo_snapshot.runner import RunRequest, snapshot_run

SECRET_VALUE = "S3CR3T_VALUE_9f8e7d6c"
LEAK = "FAKE_LEAK_ABCDEFGH12"
KEEP_ENV = "[export]\nexclude_paths = []\n"  # disable path exclusions: the guard must stop it
SCRUB = '[secret_scan]\non_finding = "scrub"\n'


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


@pytest.mark.parametrize("emit_tree", [True, False])
def test_given_content_and_filename_findings_when_scrubbed_then_only_clean_bytes_are_uploaded(
    sandbox, emit_tree
):
    original = f"header\r\nkey = {LEAK}\r\nfooter"
    expected = b"header\r\n[SCRUBBED by repo-snapshot: fake-leak]\r\nfooter"
    source = sandbox.make_repo("scrubbable", {"notes.txt": original, ".env": SECRET_VALUE})
    cfg = sandbox.load(KEEP_ENV + f"emit_browsable_tree = {str(emit_tree).lower()}\n" + SCRUB)

    summary = snapshot_run(cfg, RunRequest())

    (result,) = summary.repos
    assert (summary.exit_code, result.export_status, result.secret_scan_status) == (
        0,
        "EXPORTED",
        "SCRUBBED",
    )
    (snap,) = snapshot_dirs(sandbox)
    tree = snap / "repos" / "scrubbable"
    if emit_tree:
        assert (tree / "notes.txt").read_bytes() == expected
        assert not (tree / ".env").exists()
    else:
        assert not tree.exists()
    archive = snap / "zips" / "scrubbable.zip"
    with zipfile.ZipFile(archive) as zf:
        assert zf.namelist() == ["notes.txt"]
        assert zf.read("notes.txt") == expected
    assert (result.files, result.excluded_files, result.raw_bytes) == (1, 1, len(expected))
    assert result.zip_bytes == archive.stat().st_size
    assert result.zip_sha256 == hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = json.loads((snap / "manifest.json").read_text())
    (entry,) = manifest["repos"]
    assert entry["secret_scan_status"] == "SCRUBBED"
    assert {(f["file"], f["rule"], f["line_hash"]) for f in entry["scrubbed_findings"]} == {
        (".env", "secret-filename:.env", ""),
        ("notes.txt", "fake-leak", line_hash(f"key = {LEAK}")),
    }
    report = (snap / "MANIFEST.md").read_text()
    assert "scrubbable: scrubbed" in report and "notes.txt:2" in report and ".env" in report
    assert all(value not in all_text(sandbox) for value in (LEAK, SECRET_VALUE))
    assert (source / "notes.txt").read_bytes() == original.encode()
    assert (source / ".env").read_text() == SECRET_VALUE
    rerun = snapshot_run(cfg, RunRequest(no_upload=True, output_dir=str(sandbox.root / "again")))
    assert rerun.repos[0].zip_sha256 == result.zip_sha256


@pytest.mark.parametrize("policy", ["scrub", "fail_repo"])
def test_given_unresolved_finding_when_export_runs_then_no_blocked_artifact_is_uploaded(
    sandbox, policy, monkeypatch
):
    if policy == "scrub":
        monkeypatch.setenv("FAKE_GITLEAKS_NO_LINE", "1")
    sandbox.make_repo("leaky", {"notes.txt": f"{LEAK}\n{LEAK}\n"})
    sandbox.make_repo("clean")
    cfg = sandbox.load(f'[secret_scan]\non_finding = "{policy}"\n')

    summary = snapshot_run(cfg, RunRequest())

    clean, leaky = summary.repos
    assert summary.exit_code == 10 and clean.export_status == "EXPORTED"
    assert leaky.export_status == "BLOCKED_SECRET" and leaky.secret_scan_status == "BLOCKED"
    assert ("notes.txt" if policy == "scrub" else "notes.txt:1") in leaky.error
    assert ("leaky: scrub did not clear the findings" in summary.warnings) == (policy == "scrub")
    (snap,) = snapshot_dirs(sandbox)
    assert not (snap / "zips" / "leaky.zip").exists()
    assert not (snap / "repos" / "leaky").exists()
    assert LEAK not in all_text(sandbox)


def test_given_scan_path_exclusions_when_exported_then_globs_filter_both_outputs(sandbox):
    for name in ("first", "second"):
        sandbox.make_repo(name, {"shared/example.txt": LEAK, "local.txt": "example", "keep": "ok"})
    cfg = sandbox.load(
        '[secret_scan]\nexclude_paths = ["shared/**"]\nrepo_exclude_paths = { first = ["local.txt"] }\n'
    )

    summary = snapshot_run(cfg, RunRequest())

    assert summary.exit_code == 0
    (snap,) = snapshot_dirs(sandbox)
    for result, expected in zip(summary.repos, (["keep"], ["keep", "local.txt"]), strict=True):
        tree = snap / "repos" / result.name
        assert (
            sorted(p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file())
            == expected
        )
        with zipfile.ZipFile(snap / "zips" / f"{result.name}.zip") as zf:
            assert zf.namelist() == expected
        assert result.excluded_files == 3 - len(expected)


def test_given_rescan_reveals_later_match_when_scrubbing_then_both_matches_are_removed(sandbox):
    sandbox.make_repo("sample", {"notes.txt": f"{LEAK}\npublic note\n{LEAK}\n"})
    cfg = sandbox.write_config(SCRUB)

    outcome = sandbox.cli("run", "--config", str(cfg), "--json")

    assert outcome.returncode == 0, outcome.stderr
    (repo,) = json.loads(outcome.stdout)["repos"]
    assert repo["secret_scan_status"] == "SCRUBBED"
    assert [item["line"] for item in repo["scrubbed_findings"]] == [1, 3]
    (snap,) = snapshot_dirs(sandbox)
    assert (snap / "repos/sample/notes.txt").read_text() == (
        "[SCRUBBED by repo-snapshot: fake-leak]\npublic note\n"
        "[SCRUBBED by repo-snapshot: fake-leak]\n"
    )
    assert LEAK not in all_text(sandbox)


def test_given_persistent_finding_when_scrubbing_then_drop_only_the_affected_file(sandbox):
    sandbox.make_repo("sample", {"notes.txt": (LEAK + "\n") * 5, "public.md": "Public note\n"})
    cfg = sandbox.write_config(SCRUB)

    done = sandbox.cli("run", "--config", str(cfg), "--json", check=True)

    (repo,) = json.loads(done.stdout)["repos"]
    assert repo["secret_scan_status"] == "SCRUBBED"
    assert repo["excluded_files"] == 1 and repo["files"] == 1
    (snap,) = snapshot_dirs(sandbox)
    with zipfile.ZipFile(snap / "zips/sample.zip") as exported:
        assert exported.namelist() == ["public.md"]
    assert not (snap / "repos/sample/notes.txt").exists()
    assert LEAK not in all_text(sandbox)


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


PRIVACY = "FAKE_PRIVACY_ABCDEFGH12"
OWN_RULE = "[[rules]]\nid = \"fake-privacy\"\nregex = '''FAKE_PRIVACY'''\n"


def line_hash(text):
    from repo_snapshot.secrets import line_hash as real

    return real(text)


def allow(fingerprint, reason="reviewed fixture"):
    return (
        f'[[secret_scan.allow_fingerprints]]\nfingerprint = "{fingerprint}"\nreason = "{reason}"\n'
    )


def skip(repo, *rules, reason="privacy rules of the repo, reviewed"):
    ids = ", ".join(f'"{r}"' for r in rules)
    return (
        f'[[secret_scan.skip_custom_rules]]\nrepo = "{repo}"\nrules = [{ids}]\n'
        f'reason = "{reason}"\n'
    )


def test_given_reviewed_fingerprint_when_scanned_then_repo_uploads_and_run_says_so(sandbox):
    sandbox.make_repo("leaky", {"notes.txt": f"key = {LEAK}\n"})
    cfg = sandbox.load(allow(f"leaky:notes.txt:fake-leak:{line_hash(f'key = {LEAK}')}"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "EXPORTED"
    assert summary.exit_code == 0
    assert any("1 finding(s) allowed by fingerprint" in w for w in summary.warnings)
    assert LEAK not in all_text(sandbox).replace(f"key = {LEAK}", "")


def test_fingerprint_review_requires_reviewer_and_date_together(sandbox):
    sandbox.make_repo("sample", {"notes.txt": f"{LEAK}\n"})
    tracked = allow(f"sample:notes.txt:fake-leak:{line_hash(LEAK)}") + 'reviewer = "Operator"\n'
    incomplete = sandbox.write_config(tracked)

    refused = sandbox.cli("run", "--config", str(incomplete), "--json")

    assert refused.returncode == 78
    assert "reviewer and reviewed_on" in refused.stderr
    assert not sandbox.rclone_calls()
    config = sandbox.write_config(tracked + 'reviewed_on = "2026-12-11"\n')
    shown = sandbox.cli("config", "show", "--effective", "--config", str(config), check=True)
    assert 'reviewer = "Operator"' in shown.stdout
    assert 'reviewed_on = "2026-12-11"' in shown.stdout
    done = sandbox.cli("run", "--config", str(config), "--json", check=True)
    assert json.loads(done.stdout)["repos"][0]["secret_scan_status"] == "CLEAN"


def test_given_fingerprint_for_other_line_when_scanned_then_new_hit_in_same_file_still_blocks(
    sandbox,
):
    sandbox.make_repo("leaky", {"notes.txt": f"ok\nkey = {LEAK}\n"})
    cfg = sandbox.load(allow(f"leaky:notes.txt:fake-leak:{line_hash('ok')}"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "BLOCKED_SECRET"
    assert "notes.txt:2" in (summary.repos[0].error or "")


def test_given_allowed_line_moves_down_the_file_when_scanned_then_it_is_still_allowed(sandbox):
    sandbox.make_repo("leaky", {"notes.txt": f"one\ntwo\nthree\nkey = {LEAK}\n"})
    cfg = sandbox.load(allow(f"leaky:notes.txt:fake-leak:{line_hash(f'key = {LEAK}')}"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "EXPORTED"
    assert any("1 finding(s) allowed by fingerprint" in w for w in summary.warnings)


def test_given_allowed_line_text_changes_when_scanned_then_it_blocks_again(sandbox):
    sandbox.make_repo("leaky", {"notes.txt": f"key2 = {LEAK}\n"})
    cfg = sandbox.load(allow(f"leaky:notes.txt:fake-leak:{line_hash(f'key = {LEAK}')}"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "BLOCKED_SECRET"


def test_a_multiline_finding_requires_the_entire_span_to_match_its_fingerprint(
    sandbox, monkeypatch
):
    source = "start of match"
    sandbox.make_repo("sample", {"notes.txt": f"{source}\n{LEAK}\n"})
    monkeypatch.setenv("FAKE_GITLEAKS_SPAN_NEXT_LINE", "1")
    prefix = "sample:notes.txt:fake-leak:"
    config = sandbox.write_config(allow(prefix + line_hash(source)))

    blocked = sandbox.cli("run", "--config", str(config), "--json")

    assert blocked.returncode == 3
    span_hash = line_hash(source + "\n" + LEAK)
    assert span_hash in json.loads(blocked.stdout)["repos"][0]["error"]
    config = sandbox.write_config(allow(prefix + span_hash))
    done = sandbox.cli("run", "--config", str(config), "--json", check=True)
    assert json.loads(done.stdout)["repos"][0]["export_status"] == "EXPORTED"


def test_given_blocked_repo_when_scanned_then_the_error_names_the_line_hash_to_allow(sandbox):
    sandbox.make_repo("leaky", {"notes.txt": f"key = {LEAK}\n"})

    summary = snapshot_run(sandbox.load(), RunRequest())

    assert summary.repos[0].export_status == "BLOCKED_SECRET"
    assert line_hash(f"key = {LEAK}") in (summary.repos[0].error or "")


def test_given_fingerprint_for_other_repo_when_scanned_then_it_does_not_apply(sandbox):
    sandbox.make_repo("leaky", {"notes.txt": f"key = {LEAK}\n"})
    cfg = sandbox.load(allow(f"elsewhere:notes.txt:fake-leak:{line_hash(f'key = {LEAK}')}"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "BLOCKED_SECRET"


def test_given_custom_privacy_rule_listed_and_defined_by_repo_when_scanned_then_skipped(sandbox):
    sandbox.make_repo("mine", {".gitleaks.toml": OWN_RULE, "doc.md": f"path {PRIVACY}\n"})
    cfg = sandbox.load(skip("mine", "fake-privacy"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "EXPORTED"
    assert any("1 skipped as custom privacy rules" in w for w in summary.warnings)


def test_given_rule_listed_but_not_defined_by_the_repo_when_scanned_then_it_still_blocks(sandbox):
    sandbox.make_repo("mine", {"doc.md": f"path {PRIVACY}\n"})
    cfg = sandbox.load(skip("mine", "fake-privacy"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "BLOCKED_SECRET"


def test_given_builtin_rule_in_skip_list_when_scanned_then_it_still_blocks(sandbox):
    sandbox.make_repo("mine", {".gitleaks.toml": OWN_RULE, "notes.txt": f"key = {LEAK}\n"})
    cfg = sandbox.load(skip("mine", "fake-privacy"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "BLOCKED_SECRET"
    assert "fake-leak" in (summary.repos[0].error or "")


HASH = "0123456789ab"


def test_given_fingerprint_without_reason_or_bad_shape_when_loading_then_config_is_refused(
    sandbox,
):
    import pytest

    from repo_snapshot._foundation import ConfigError

    for bad in (
        f'[[secret_scan.allow_fingerprints]]\nfingerprint = "leaky:notes.txt:fake-leak:{HASH}"\n',
        allow(f"notes.txt:fake-leak:{HASH}"),
        allow(f"repo:tests/*:fake-leak:{HASH}"),
        allow("leaky:notes.txt:fake-leak:1"),
        allow("leaky:notes.txt:fake-leak:12"),
        allow(f"leaky:notes.txt:fake-leak:{HASH.upper()}"),
        allow(f"leaky:notes.txt:fake-leak:{HASH}ab"),
        allow(f"leaky:/abs/notes.txt:fake-leak:{HASH}"),
    ):
        with pytest.raises(ConfigError):
            sandbox.load(bad)


GENERIC = "FAKE_GENERIC_ABCDEFGH12"
REDEFINED_BUILTIN = "[[rules]]\nid = \"generic-api-key\"\nregex = '''FAKE_GENERIC'''\n"


def test_given_builtin_rule_id_in_skip_list_when_loading_then_config_is_refused_naming_version(
    sandbox,
):
    import pytest

    from repo_snapshot._foundation import ConfigError

    with pytest.raises(ConfigError) as err:
        sandbox.load(skip("mine", "generic-api-key"))

    assert "generic-api-key" in str(err.value)
    assert "8.30.1" in str(err.value)


def test_given_repo_redefines_builtin_id_and_skip_names_it_when_scanned_then_it_still_blocks(
    sandbox,
):
    import asyncio

    from repo_snapshot.config import SecretScanConfig, SkippedRules
    from repo_snapshot.secrets import BLOCKED, scan_staged_repo

    tree = sandbox.make_repo(
        "mine", {".gitleaks.toml": REDEFINED_BUILTIN, "doc.md": f"k {GENERIC}\n"}
    )
    cfg = SecretScanConfig.model_construct(
        enabled=True,
        tool="gitleaks",
        timeout_seconds=30,
        skip_custom_rules=[
            SkippedRules.model_construct(repo="mine", rules=["generic-api-key"], reason="unchecked")
        ],
        allow_fingerprints=[],
    )

    result = asyncio.run(
        scan_staged_repo(tree, None, cfg, scanner_path=str(sandbox.bin / "gitleaks"), repo="mine")
    )

    assert result.status == BLOCKED
    assert result.findings[0].rule == "generic-api-key"


def test_given_finding_without_line_when_fingerprint_matches_the_file_then_it_still_blocks(
    sandbox, monkeypatch
):
    monkeypatch.setenv("FAKE_GITLEAKS_NO_LINE", "1")
    sandbox.make_repo("leaky", {"notes.txt": f"key = {LEAK}\n"})
    cfg = sandbox.load(allow(f"leaky:notes.txt:fake-leak:{line_hash(f'key = {LEAK}')}"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "BLOCKED_SECRET"


def test_given_skip_for_another_repo_when_scanned_then_this_repo_still_blocks(sandbox):
    sandbox.make_repo("mine", {".gitleaks.toml": OWN_RULE, "doc.md": f"path {PRIVACY}\n"})
    cfg = sandbox.load(skip("elsewhere", "fake-privacy"))

    summary = snapshot_run(cfg, RunRequest())

    assert summary.repos[0].export_status == "BLOCKED_SECRET"


def test_given_skip_without_reason_or_rules_when_loading_then_config_is_refused(sandbox):
    import pytest

    from repo_snapshot._foundation import ConfigError

    for bad in (
        '[[secret_scan.skip_custom_rules]]\nrepo = "mine"\nrules = ["fake-privacy"]\n',
        '[[secret_scan.skip_custom_rules]]\nrepo = "mine"\nrules = []\nreason = "reviewed ok"\n',
        skip("a/b", "fake-privacy"),
    ):
        with pytest.raises(ConfigError):
            sandbox.load(bad)


def test_given_installed_gitleaks_when_compared_then_vendored_builtin_ids_match_its_version():
    import re
    import shutil
    import subprocess

    import pytest

    from repo_snapshot.gitleaks_builtin_rules import GITLEAKS_BUILTIN_VERSION

    exe = shutil.which("gitleaks")
    if exe is None:
        pytest.skip("gitleaks is not installed")
    out = subprocess.run([exe, "version"], capture_output=True, text=True, check=False).stdout
    found = re.search(r"\d+\.\d+\.\d+", out)
    assert found is not None
    assert found.group(0) == GITLEAKS_BUILTIN_VERSION, (
        "refresh gitleaks_builtin_rules.py from config/gitleaks.toml at the installed tag"
    )
