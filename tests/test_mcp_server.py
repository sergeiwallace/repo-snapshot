"""T-1.5 MCP tool primitive: real stdio server via the SDK client, dispatcher parity."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest

pytest.importorskip("mcp")

from mcp import Client  # noqa: E402
from mcp.client.stdio import StdioServerParameters  # noqa: E402

from repo_snapshot.mcp_server import MAX_RESPONSE_BYTES, _bounded, dispatch  # noqa: E402

TOOLS = {"snapshot_run", "snapshot_sync", "snapshot_archive", "snapshot_status", "snapshot_doctor"}


def server_params(sb) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "repo_snapshot.cli",
            "mcp",
            "serve",
            "--transport",
            "stdio",
            "--config",
            str(sb.write_config()),
        ],
        env=dict(os.environ),
    )


def with_client(sb, coro_fn):
    async def main():
        async with Client(server_params(sb)) as client:
            return await coro_fn(client)

    return asyncio.run(asyncio.wait_for(main(), 120))


def test_given_stdio_server_when_client_connects_then_five_tools_with_hints_are_exposed(sandbox):
    async def go(client):
        return (await client.list_tools()).tools

    tools = {t.name: t for t in with_client(sandbox, go)}

    assert set(tools) == TOOLS
    assert tools["snapshot_status"].annotations.read_only_hint is True
    assert tools["snapshot_status"].annotations.idempotent_hint is True
    assert tools["snapshot_archive"].annotations.destructive_hint is True
    assert tools["snapshot_run"].annotations.destructive_hint is False
    assert tools["snapshot_run"].annotations.open_world_hint is True
    assert tools["snapshot_run"].input_schema["additionalProperties"] is False
    assert tools["snapshot_archive"].input_schema["properties"]["dry_run"]["default"] is True


def test_given_stdio_server_when_unknown_argument_then_bounded_structured_error_is_returned(
    sandbox,
):
    async def go(client):
        return await client.call_tool("snapshot_status", {"bogus": "x" * 100_000})

    result = with_client(sandbox, go)

    assert result.is_error is True
    err = result.structured_content["error"]
    assert err["code"] == "invalid_arguments"
    assert err["problems"][0]["field"] == "bogus"
    assert len(json.dumps(result.structured_content)) < 4000  # the huge value is not echoed


def test_given_stdio_server_when_status_and_dry_run_called_then_results_match_the_cli(sandbox):
    sandbox.make_repo("alpha")
    cfg = sandbox.write_config()

    async def go(client):
        status = await client.call_tool("snapshot_status", {})
        dry = await client.call_tool("snapshot_run", {"dry_run": True})
        return status, dry

    status, dry = with_client(sandbox, go)
    cli = json.loads(sandbox.cli("run", "--config", str(cfg), "--dry-run", "--json").stdout)

    assert status.is_error is False and status.structured_content["ok"] is True
    mcp_repos = [
        (r["name"], r["sync_status"], r["export_status"])
        for r in dry.structured_content["result"]["repos"]
    ]
    cli_repos = [(r["name"], r["sync_status"], r["export_status"]) for r in cli["repos"]]
    assert mcp_repos == cli_repos == [("alpha", "UP_TO_DATE", "PLANNED")]


def test_given_stdio_server_when_resources_read_then_contract_and_policy_have_no_raw_paths(
    sandbox,
):
    async def go(client):
        contract = await client.read_resource("snapshot://contract")
        policy = await client.read_resource("snapshot://policy")
        return contract, policy

    contract, policy = with_client(sandbox, go)

    doc = json.loads(contract.contents[0].text)
    assert {t["name"] for t in doc["tools"]} == TOOLS and doc["exit_codes"]["partial"] == 10
    pol = policy.contents[0].text
    assert str(sandbox.projects) not in pol and str(sandbox.home) not in pol
    assert json.loads(pol)["secret_scan"]["on_finding"] == "fail_repo"


def test_given_stdio_server_when_started_then_stdout_carries_only_json_rpc_frames(sandbox):
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "repo_snapshot.cli",
            "mcp",
            "serve",
            "--transport",
            "stdio",
            "--config",
            str(sandbox.write_config()),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(os.environ),
        text=True,
    )
    init = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        }
    )
    try:
        out, err = proc.communicate(init + "\n", timeout=30)
    finally:
        proc.kill()

    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert lines, err
    assert all(json.loads(ln)["jsonrpc"] == "2.0" for ln in lines)
    assert "mcp_serve" in err and "mcp_serve" not in out  # logs go to stderr only


def test_given_dispatcher_when_called_directly_then_it_matches_cli_mcp_call_and_needs_no_sdk(
    sandbox,
):
    sandbox.make_repo("alpha")
    cfg = sandbox.write_config()

    direct = dispatch("snapshot_sync", {"config_path": str(cfg), "dry_run": True})
    via_cli = json.loads(
        sandbox.cli(
            "mcp", "call", "snapshot_sync", "--arg-json", '{"dry_run": true}', "--config", str(cfg)
        ).stdout
    )

    assert direct["ok"] and via_cli["ok"]
    assert (
        direct["result"]["repos"][0]["sync_status"] == via_cli["result"]["repos"][0]["sync_status"]
    )


def test_given_unknown_tool_or_bad_arguments_when_mcp_call_then_cli_exits_2_with_structured_error(
    sandbox,
):
    unknown = sandbox.cli("mcp", "call", "snapshot_delete_everything")
    bad = sandbox.cli("mcp", "call", "snapshot_run", "--arg-json", '{"nope": 1}')
    not_json = sandbox.cli("mcp", "call", "snapshot_run", "--arg-json", "{oops")

    assert unknown.returncode == bad.returncode == not_json.returncode == 2
    assert json.loads(unknown.stdout)["error"]["code"] == "unknown_tool"
    assert json.loads(bad.stdout)["error"]["code"] == "invalid_arguments"


def test_given_archive_tool_without_arguments_when_called_then_it_defaults_to_dry_run(sandbox):
    sandbox.seed_snapshot("", "snapshot-20261201-000000")
    sandbox.seed_snapshot("", "snapshot-20261202-000000")
    cfg = sandbox.write_config()
    sandbox.reset_logs()

    out = dispatch("snapshot_archive", {"config_path": str(cfg)})

    assert out["ok"] and out["result"]["dry_run"] is True
    assert not ({"moveto", "purge"} & {c[0] for c in sandbox.rclone_calls()})


def test_given_oversized_result_when_bounded_then_it_fits_64_kib_and_marks_truncation():
    repos = [
        {
            "name": f"r{i}",
            "sync_status": "UP_TO_DATE",
            "export_status": "EXPORTED",
            "error": None,
            "latest_subject": "x" * 400,
        }
        for i in range(400)
    ]

    out = _bounded({"ok": True, "result": {"repos": repos, "warnings": ["w"] * 5}})

    assert len(json.dumps(out, separators=(",", ":")).encode()) <= MAX_RESPONSE_BYTES
    assert out["result"]["truncated"] is True


def test_given_expose_list_when_a_tool_is_not_listed_then_dispatch_refuses_it(sandbox):
    out = dispatch("snapshot_run", {}, expose=["snapshot_status"])

    assert out["ok"] is False and out["error"]["code"] == "unknown_tool"


def test_given_streamable_http_app_when_request_lacks_token_or_has_bad_origin_then_rejected(
    sandbox,
):
    from starlette.testclient import TestClient

    from repo_snapshot.mcp_server import make_http_app

    cfg = sandbox.load('[mcp]\nallowed_origins = ["http://127.0.0.1:8765"]\n')
    app = make_http_app(cfg, "tok-test-value", None)
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        no_token = client.post("/mcp", json=body, headers=headers)
        bad_origin = client.post(
            "/mcp",
            json=body,
            headers={
                **headers,
                "Authorization": "Bearer tok-test-value",
                "Origin": "http://evil.example",
            },
        )
        wrong_token = client.post(
            "/mcp", json=body, headers={**headers, "Authorization": "Bearer nope"}
        )

    assert no_token.status_code == 401 and wrong_token.status_code == 401
    assert bad_origin.status_code == 403


def test_given_non_loopback_bind_when_serving_http_then_config_error_is_raised(sandbox):
    from repo_snapshot._foundation import ConfigError
    from repo_snapshot.mcp_server import serve

    cfg = sandbox.load('[mcp]\ntransports = ["stdio", "streamable-http"]\nhttp_bind = "0.0.0.0"\n')

    with pytest.raises(ConfigError, match="loopback"):
        serve(cfg, transport="streamable-http")
