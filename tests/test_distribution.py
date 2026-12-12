from __future__ import annotations

import json
import sys

import pytest

from .conftest import FAKES


def test_cli_applies_priority_tiers_and_selection(sandbox):
    for name in ("alpha", "bravo", "charlie", "delta", "echo", "other"):
        sandbox.make_repo(name)
    config = sandbox.write_config("""
[source]
priority = [["delta", "bravo"], "alpha"]
include = ["alpha", "bravo", "charlie", "delta", "echo"]
exclude = ["echo"]
""")

    def names(*args):
        result = sandbox.cli("sync", "-c", str(config), "--dry-run", "--json", *args, check=True)
        return [repo["name"] for repo in json.loads(result.stdout)["repos"]]

    assert names() == ["delta", "bravo", "alpha", "charlie"]
    assert names("--tier", "1", "--repos", "bravo,alpha,other") == ["bravo"]
    assert names("--tier", "3") == ["charlie"]
    assert names("--set", 'source.unlisted="skip"') == ["delta", "bravo", "alpha"]


def test_repo_parallelism_limits_the_real_cli_workers(sandbox, monkeypatch):
    from .test_runner_parallel import overlap

    for name in "abcd":
        sandbox.make_repo(name)
    log = sandbox.root / "parallel-sync.log"
    monkeypatch.setenv("SLOW_SYNC_LOG", str(log))
    command = json.dumps([sys.executable, str(FAKES / "slow_sync.py")])
    config = sandbox.write_config(f"""
[execution]
repo_parallelism = 2
[sync]
external_sync_command = {command}
""")
    sandbox.cli("sync", "-c", str(config), "--json", check=True)
    assert overlap(log) == 2
    log.rename(sandbox.root / "configured-sync.log")
    sandbox.cli("sync", "-c", str(config), "--repo-parallelism", "1", check=True)
    assert overlap(log) == 1


@pytest.mark.parametrize(
    "override,key",
    [
        ('source.priority=["alpha", ["alpha"]]', "source.priority"),
        ('source.unlisted="first"', "source.unlisted"),
        ("execution.repo_parallelism=0", "execution.repo_parallelism"),
        ('distribute.workers.edge={ssh="-oBadOption"}', "distribute.workers.edge.ssh"),
        ("distribute.workers.edge={max_jobs=0}", "distribute.workers.edge.max_jobs"),
    ],
)
def test_distribution_config_validation_rejects_invalid_values(sandbox, override, key):
    result = sandbox.cli(
        "config", "show", "-c", str(sandbox.write_config()), "--effective", "--set", override
    )
    assert result.returncode == 78
    assert key in result.stderr


def configure_ssh(sandbox, monkeypatch):
    sandbox._write_wrapper("ssh", FAKES / "fake_ssh.py")
    log = sandbox.root / "ssh.jsonl"
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    return log


def distribution(sandbox, config, action, *args, check=True):
    return sandbox.cli("distribute", action, "-c", str(config), "--json", *args, check=check)


def test_distribute_assigns_disjoint_batches_resumes_a_lost_receipt_and_merges(
    sandbox, monkeypatch
):
    ssh_log = configure_ssh(sandbox, monkeypatch)
    for name in ("core", "client", "docs", "examples", "archive"):
        sandbox.make_repo(name, {"primary.txt": name, "secondary.txt": "second"})
    cfg = sandbox.write_config("""
[source]
priority = [["core", "client"], "docs"]
include = ["core", "client", "docs", "examples"]
[execution]
repo_parallelism = 3
[remote]
batch_parallelism = 2
batch_max_files = 1
transfers = 5
tpslimit = 9
[distribute.workers.edge-a]
ssh = "edge-a"
max_jobs = 1
repos = ["core", "docs", "examples"]
[distribute.workers.edge-b]
ssh = "edge-b"
max_jobs = 2
repos = ["client", "examples"]
""")
    assert distribution(sandbox, cfg, "status").stdout.strip() == "null"
    plan = json.loads(distribution(sandbox, cfg, "plan").stdout)
    assert [(s["repo"], s["worker"], s["wave"]) for s in plan["shards"]] == [
        ("core", "edge-a", 1),
        ("client", "edge-b", 1),
        ("docs", "edge-a", 2),
        ("examples", "edge-b", 2),
    ]
    assert plan["slots"] == 2
    assert sandbox.rclone_calls() == []
    ledger = sandbox.state_dir / "distribution/plan.json"
    stamp = (ledger.stat().st_ino, ledger.stat().st_mtime_ns)
    assert json.loads(distribution(sandbox, cfg, "plan").stdout) == plan
    assert (ledger.stat().st_ino, ledger.stat().st_mtime_ns) == stamp
    early = distribution(sandbox, cfg, "merge", check=False)
    assert early.returncode == 3 and "incomplete" in early.stderr
    changed = distribution(sandbox, cfg, "run", "--set", "remote.tpslimit=10", check=False)
    assert changed.returncode == 3 and "configuration differs" in changed.stderr

    monkeypatch.setenv("FAKE_SSH_DROP_RECEIPT", "core")
    failed = distribution(sandbox, cfg, "run", check=False)
    assert failed.returncode == 10
    status = json.loads(distribution(sandbox, cfg, "status").stdout)
    assert [s["state"] for s in status["shards"]] == ["failed", "done", "pending", "pending"]
    assert not (sandbox.projects_drive / "LATEST_SNAPSHOT.md").exists()
    calls = sandbox.calls_of("copy")
    assert len(calls) == 6
    assert all(call[call.index("--transfers") + 1] == "2" for call in calls)
    assert all(float(call[call.index("--tpslimit") + 1]) == 4.5 for call in calls)

    monkeypatch.delenv("FAKE_SSH_DROP_RECEIPT")
    done = json.loads(distribution(sandbox, cfg, "run").stdout)
    assert done["id"] == plan["id"]
    assert [s["state"] for s in done["shards"]] == ["done"] * 4
    paths = [
        p
        for shard in done["shards"]
        for b in shard["result"]["batches"].values()
        for p in b["files"]
    ]
    assert len(paths) == len(set(paths)) == 12
    assert len(sandbox.calls_of("copy")) == 12
    events = [json.loads(line) for line in ssh_log.read_text().splitlines()]
    active = set()
    peak = 0
    for event, host, name, _ in sorted(events, key=lambda row: row[-1]):
        if name is not None:
            if event == "start":
                assert host not in active
                active.add(host)
                peak = max(peak, len(active))
            else:
                active.remove(host)
    assert peak == 2
    assert [name for event, _, name, _ in events if event == "start"].count("client") == 1

    extra = sandbox.projects_drive / f".distributed-{plan['id']}" / "unexpected.txt"
    extra.write_text("not a shard file")
    invalid = distribution(sandbox, cfg, "merge", check=False)
    assert invalid.returncode == 3 and "do not match" in invalid.stderr
    assert sandbox.calls_of("moveto") == []
    extra.rename(sandbox.root / "unexpected.txt")
    previous = sandbox.seed_snapshot("", "snapshot-20260101-010101")
    pointer = sandbox.projects_drive / "LATEST_SNAPSHOT.md"
    pointer.write_text(previous.name)
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "pointer")
    interrupted = distribution(sandbox, cfg, "merge", check=False)
    assert interrupted.returncode == 3 and "Repeat distribute merge" in interrupted.stderr
    assert len(sandbox.calls_of("moveto")) == 1
    assert previous.is_dir() and pointer.read_text() == previous.name
    monkeypatch.delenv("FAKE_RCLONE_FAIL")
    merged = json.loads(distribution(sandbox, cfg, "merge").stdout)
    assert merged["merged"] and len(sandbox.calls_of("moveto")) == 2
    assert (sandbox.projects_drive / "Archive/snapshots" / previous.name).is_dir()
    root = sandbox.projects_drive / merged["snapshot"]
    assert not (root / ".sync-incomplete").exists()
    assert set(paths) <= {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    manifest = json.loads((root / "manifest.json").read_text())
    assert {repo["name"] for repo in manifest["repos"]} == {s["repo"] for s in done["shards"]}
    assert merged["snapshot"] in pointer.read_text()
    mtime = pointer.stat().st_mtime_ns
    call_count = len(sandbox.rclone_calls())
    distribution(sandbox, cfg, "merge")
    assert len(sandbox.rclone_calls()) == call_count and pointer.stat().st_mtime_ns == mtime


def test_batch_failure_resumes_the_same_worker_journal(sandbox, monkeypatch):
    configure_ssh(sandbox, monkeypatch)
    sandbox.make_repo("core", {"a.txt": "good", "b.txt": "temporarily slow"})
    cfg = sandbox.write_config("""
[export]
emit_zips = false
[remote]
batch_max_files = 1
batch_timeout_seconds = 0.6
batch_retries = 0
[distribute.workers.edge]
ssh = "edge"
""")
    distribution(sandbox, cfg, "plan")
    monkeypatch.setenv("FAKE_RCLONE_TIMEOUT_FILE", "repos/core/b.txt")
    assert distribution(sandbox, cfg, "run", check=False).returncode == 10
    monkeypatch.delenv("FAKE_RCLONE_TIMEOUT_FILE")
    sandbox.reset_logs()
    summary = json.loads(distribution(sandbox, cfg, "run").stdout)
    assert summary["shards"][0]["state"] == "done"
    assert sandbox.rclone_transfers() == [["repos/core/b.txt"]]
    assert len(sandbox.calls_of("size")) == 2


def test_plan_discovers_a_repository_that_exists_only_on_a_remote_worker(sandbox, monkeypatch):
    configure_ssh(sandbox, monkeypatch)
    homes = sandbox.root / "hosts"
    remote_projects = homes / "edge" / "projects"
    local_projects = sandbox.home / "projects"
    remote_projects.mkdir(parents=True)
    local_projects.mkdir()
    monkeypatch.setenv("FAKE_SSH_HOMES", str(homes))
    sandbox.make_repo("local-app").rename(local_projects / "local-app")
    sandbox.make_repo("remote-app").rename(remote_projects / "remote-app")
    cfg = sandbox.write_config("""
[source]
projects_dir = "~/projects"
priority = ["remote-app"]
[distribute.workers.here]
ssh = "local"
[distribute.workers.there]
ssh = "edge"
""")
    plan = json.loads(distribution(sandbox, cfg, "plan").stdout)
    assert [(s["repo"], s["worker"]) for s in plan["shards"]] == [
        ("remote-app", "there"),
        ("local-app", "here"),
    ]
    done = json.loads(distribution(sandbox, cfg, "run").stdout)
    assert all(shard["state"] == "done" for shard in done["shards"])


def test_distribution_omits_origin_url_credentials_from_ledgers(sandbox):
    from .conftest import git

    repo = sandbox.make_repo("core")
    git(
        "config",
        "remote.origin.url",
        "https://github.com/example/core.git?token=synthetic-value",
        cwd=repo,
    )
    cfg = sandbox.write_config("""
[sync]
enabled = false
[distribute.workers.local]
ssh = "local"
""")
    for action in ("plan", "run", "merge"):
        response = distribution(sandbox, cfg, action)
        assert "synthetic-value" not in response.stdout + response.stderr
    merged = json.loads(response.stdout)
    manifest = json.loads(
        (sandbox.projects_drive / merged["snapshot"] / "manifest.json").read_text()
    )
    assert manifest["repos"][0]["remote_url"] == "https://github.com/example/core.git"
