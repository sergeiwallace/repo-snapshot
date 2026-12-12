"""MCP tool primitive: one dispatcher shared by ``mcp serve`` and ``mcp call``.

``dispatch`` has no dependency on the MCP SDK, so CLI and MCP share one validated code
path. The SDK is imported only by ``serve``, which needs the ``[mcp]`` extra.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import __version__
from ._foundation import EXIT_CONFIG, EXIT_FATAL, EXIT_OK, EXIT_PARTIAL, EXIT_USAGE, ConfigError
from .config import SnapshotConfig, load_config
from .runner import (
    ArchiveRequest,
    DoctorRequest,
    RunRequest,
    StatusRequest,
    SyncRequest,
    snapshot_archive,
    snapshot_doctor,
    snapshot_run,
    snapshot_status,
    snapshot_sync,
)

MAX_RESPONSE_BYTES = 64 * 1024
MAX_ERROR_CHARS = 600
ALL_TOOLS = (
    "snapshot_run",
    "snapshot_sync",
    "snapshot_archive",
    "snapshot_status",
    "snapshot_doctor",
)


class RunArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repos: list[str] | None = None
    tier: int | None = Field(default=None, ge=1)
    skip_sync: bool = False
    skip_archive: bool = False
    dry_run: bool = False
    config_path: str | None = None


class SyncArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repos: list[str] | None = None
    tier: int | None = Field(default=None, ge=1)
    dry_run: bool = False
    config_path: str | None = None


class ArchiveArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: bool = True
    config_path: str | None = None


class ConfigOnlyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config_path: str | None = None


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    args: type[BaseModel]
    handler: Callable[[SnapshotConfig, Any], Any]
    read_only: bool
    destructive: bool
    idempotent: bool


def _run(cfg: SnapshotConfig, a: RunArgs):
    return snapshot_run(
        cfg,
        RunRequest(
            repos=a.repos,
            tier=a.tier,
            skip_sync=a.skip_sync,
            skip_archive=a.skip_archive,
            dry_run=a.dry_run,
        ),
    )


TOOL_DEFS: dict[str, ToolDef] = {
    "snapshot_run": ToolDef(
        "snapshot_run",
        "Sync, export, secret-scan, upload, promote, archive and prune a snapshot.",
        RunArgs,
        _run,
        False,
        False,
        False,
    ),
    "snapshot_sync": ToolDef(
        "snapshot_sync",
        "Safely fast-forward clean local repos and report each repo's status; exports nothing.",
        SyncArgs,
        lambda c, a: snapshot_sync(c, SyncRequest(repos=a.repos, tier=a.tier, dry_run=a.dry_run)),
        False,
        False,
        False,
    ),
    "snapshot_archive": ToolDef(
        "snapshot_archive",
        "Move superseded snapshots to the archive and apply retention. Defaults to dry_run=true.",
        ArchiveArgs,
        lambda c, a: snapshot_archive(c, ArchiveRequest(dry_run=a.dry_run)),
        False,
        True,
        False,
    ),
    "snapshot_status": ToolDef(
        "snapshot_status",
        "Read the last run summary, lock state and the latest remote snapshot pointer.",
        ConfigOnlyArgs,
        lambda c, a: snapshot_status(c, StatusRequest()),
        True,
        False,
        True,
    ),
    "snapshot_doctor": ToolDef(
        "snapshot_doctor",
        "Check config, tool versions, remote reachability and free space.",
        ConfigOnlyArgs,
        lambda c, a: snapshot_doctor(c, DoctorRequest()),
        True,
        False,
        True,
    ),
}
_OPEN_WORLD = True


def input_schema(tool: ToolDef) -> dict[str, Any]:
    schema = tool.args.model_json_schema()
    schema["additionalProperties"] = False
    schema.pop("title", None)
    return schema


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message[:MAX_ERROR_CHARS], **extra}}


def _bounded(payload: dict[str, Any]) -> dict[str, Any]:
    """Serialize compactly; shrink per-repo detail until the response fits 64 KiB."""

    def size(p: dict[str, Any]) -> int:
        return len(json.dumps(p, separators=(",", ":")).encode())

    if size(payload) <= MAX_RESPONSE_BYTES:
        return payload
    result = dict(payload["result"])
    result["truncated"] = True
    if "repos" in result:
        result["repos"] = [
            {k: r.get(k) for k in ("name", "sync_status", "export_status", "error")}
            for r in result["repos"]
        ]
        shrunk = {"ok": True, "result": result}
        if size(shrunk) <= MAX_RESPONSE_BYTES:
            return shrunk
        result["repos"] = []
    for key in ("excluded", "warnings"):
        if key in result:
            result[key] = result[key][:20]
    return {"ok": True, "result": result}


def dispatch(
    tool: str, arguments: dict[str, Any] | None, *, expose: list[str] | None = None
) -> dict[str, Any]:
    """Validate ``arguments`` and run ``tool``; always returns a bounded structured dict."""
    allowed = set(expose) if expose is not None else set(ALL_TOOLS)
    if tool not in TOOL_DEFS or tool not in allowed:
        return _error("unknown_tool", f"unknown tool {tool!r}", available=sorted(allowed))
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return _error("invalid_arguments", "arguments must be a JSON object")
    definition = TOOL_DEFS[tool]
    try:
        args = definition.args.model_validate(arguments)
    except ValidationError as exc:
        problems = [
            {"field": ".".join(str(p) for p in e["loc"]) or "(root)", "problem": e["type"]}
            for e in exc.errors()[:10]
        ]
        return _error("invalid_arguments", f"invalid arguments for {tool}", problems=problems)
    try:
        cfg = load_config(getattr(args, "config_path", None))
        result = definition.handler(cfg, args)
    except ConfigError as exc:
        return _error("config_error", str(exc))
    except Exception as exc:
        return _error("internal_error", f"{type(exc).__name__}: {exc}")
    return _bounded({"ok": True, "result": json.loads(result.model_dump_json())})


def contract_document() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "server": "repo-snapshot",
        "version": __version__,
        "tools": [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": input_schema(t),
                "read_only": t.read_only,
                "destructive": t.destructive,
            }
            for t in TOOL_DEFS.values()
        ],
        "exit_codes": {
            "ok": EXIT_OK,
            "usage": EXIT_USAGE,
            "fatal": EXIT_FATAL,
            "partial": EXIT_PARTIAL,
            "config": EXIT_CONFIG,
        },
        "max_response_bytes": MAX_RESPONSE_BYTES,
    }


def policy_document(cfg: SnapshotConfig) -> dict[str, Any]:
    """Effective policy with no raw paths, remote names or tokens."""
    return {
        "schema_version": 1,
        "discovery_mode": cfg.source.discovery_mode,
        "exclude_repo_globs": len(cfg.source.exclude_repos),
        "allowed_remote_owner_entries": len(cfg.source.allowed_remote_owners),
        "denied_remote_patterns": len(cfg.source.denied_remote_patterns),
        "export_exclude_path_globs": len(cfg.export.exclude_paths),
        "ref_policy": cfg.export.ref_policy,
        "secret_scan": {
            "enabled": cfg.secret_scan.enabled,
            "required": cfg.secret_scan.required,
            "on_finding": cfg.secret_scan.on_finding,
        },
        "retention": {
            "keep_daily": cfg.retention.keep_daily,
            "keep_weekly": cfg.retention.keep_weekly,
            "keep_monthly": cfg.retention.keep_monthly,
            "min_keep_snapshots": cfg.retention.min_keep_snapshots,
        },
        "max_workers": cfg.execution.repo_parallelism,
    }


# ---------------------------------------------------------------------------
# serving (needs the optional MCP SDK)
# ---------------------------------------------------------------------------


def build_server(cfg: SnapshotConfig, default_config_path: str | None = None):
    """Create the low-level MCP server exposing the configured tools and two resources."""
    import anyio.to_thread
    from mcp import types
    from mcp.server import Server

    expose = [t for t in cfg.mcp.expose if t in TOOL_DEFS]

    async def list_tools(ctx, params):
        tools = []
        for name in expose:
            d = TOOL_DEFS[name]
            tools.append(
                types.Tool(
                    name=name,
                    description=d.description,
                    input_schema=input_schema(d),
                    annotations=types.ToolAnnotations(
                        read_only_hint=d.read_only,
                        destructive_hint=d.destructive,
                        idempotent_hint=d.idempotent,
                        open_world_hint=_OPEN_WORLD,
                    ),
                )
            )
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params):
        args = dict(params.arguments or {})
        known = TOOL_DEFS.get(params.name)
        if (
            default_config_path
            and known is not None
            and "config_path" not in args
            and "config_path" in known.args.model_fields
        ):
            args["config_path"] = default_config_path
        payload = await anyio.to_thread.run_sync(lambda: dispatch(params.name, args, expose=expose))
        return types.CallToolResult(
            content=[
                types.TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))
            ],
            structured_content=payload,
            is_error=not payload.get("ok", False),
        )

    async def list_resources(ctx, params):
        return types.ListResourcesResult(
            resources=[
                types.Resource(
                    name="contract",
                    uri="snapshot://contract",
                    mime_type="application/json",
                    description="Tool catalog, schemas and exit codes.",
                ),
                types.Resource(
                    name="policy",
                    uri="snapshot://policy",
                    mime_type="application/json",
                    description="Effective redacted policy summary.",
                ),
            ]
        )

    async def read_resource(ctx, params):
        uri = str(params.uri)
        if uri == "snapshot://contract":
            doc = contract_document()
        elif uri == "snapshot://policy":
            doc = policy_document(cfg)
        else:
            raise ValueError(f"unknown resource {uri!r}")
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri, mime_type="application/json", text=json.dumps(doc, indent=2)
                )
            ]
        )

    return Server(
        "repo-snapshot",
        version=__version__,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        on_list_resources=list_resources,
        on_read_resource=read_resource,
    )


def make_http_app(cfg: SnapshotConfig, token: str, config_path: str | None = None):
    """Streamable-HTTP ASGI app: loopback bind only, Origin allowlist, bearer token."""
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    server = build_server(cfg, config_path)
    allowed = cfg.mcp.allowed_origins
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
        allowed_origins=allowed or ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
    )
    app = server.streamable_http_app(transport_security=security, host=cfg.mcp.http_bind)

    class Guard(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            origin = request.headers.get("origin")
            if origin and allowed and origin not in allowed:
                return JSONResponse({"error": "origin not allowed"}, status_code=403)
            supplied = request.headers.get("authorization", "")
            if not secrets.compare_digest(supplied, f"Bearer {token}"):
                return JSONResponse({"error": "missing or invalid bearer token"}, status_code=401)
            return await call_next(request)

    app.add_middleware(Guard)
    return app


def serve(
    cfg: SnapshotConfig,
    *,
    transport: str = "stdio",
    port: int = 8765,
    config_path: str | None = None,
) -> None:
    import anyio

    if not cfg.mcp.enabled:
        raise ConfigError("mcp.enabled = false", key="mcp.enabled")
    if transport not in cfg.mcp.transports:
        raise ConfigError(
            f"transport {transport!r} not enabled in mcp.transports", key="mcp.transports"
        )
    if transport == "stdio":
        from mcp.server.stdio import stdio_server

        server = build_server(cfg, config_path)

        async def run_stdio() -> None:
            async with stdio_server() as (read, write):
                await server.run(read, write, server.create_initialization_options())

        anyio.run(run_stdio)
        return

    import ipaddress

    import uvicorn

    host = cfg.mcp.http_bind
    if not ipaddress.ip_address(host).is_loopback:
        raise ConfigError("mcp.http_bind must be a loopback address", key="mcp.http_bind")
    token = secrets.token_urlsafe(32)
    token_file = cfg.state_dir / "mcp-http-token"
    from ._foundation import atomic_write_text

    atomic_write_text(token_file, token + "\n")
    import sys

    print(f"mcp http token written to {token_file} (mode 0600)", file=sys.stderr)
    uvicorn.run(make_http_app(cfg, token, config_path), host=host, port=port, log_level="warning")
