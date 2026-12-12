"""Per-repo result model and renderers for MANIFEST.md, manifest.json and pointer files."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from . import __version__
from ._foundation import atomic_write_text
from .secrets import SecretFinding

if TYPE_CHECKING:
    from .config import SnapshotConfig

SCHEMA_VERSION = 1
TOOL = "repo-snapshot"


class RepoResult(BaseModel):
    name: str
    remote_url: str = ""
    sync_status: str = ""
    sync_detail: str = ""
    export_status: str = "SKIPPED"
    export_ref: str = ""
    commit_sha: str = ""
    commit_date: str = ""
    latest_subject: str = ""
    files: int = 0
    excluded_files: int = 0
    export_exclude_paths: list[str] = Field(default_factory=list)
    raw_bytes: int = 0
    zip_bytes: int = 0
    zip_sha256: str | None = None
    secret_scan_status: str = "SKIPPED"
    scrubbed_findings: list[SecretFinding] = Field(default_factory=list)
    duration_seconds: float = 0.0
    error: str | None = None

    @property
    def exported(self) -> bool:
        return self.export_status == "EXPORTED"


@dataclass
class ManifestInput:
    snapshot_name: str
    created_at_utc: datetime
    repos: list[RepoResult]
    excluded: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def consumer_block(pointer_name: str = "LATEST_SNAPSHOT.md") -> str:
    return (
        "## How to Use This Snapshot (ChatGPT & Gemini Sessions)\n\n"
        f"1. Open `{pointer_name}` in the drive root to find the active `snapshot-*` folder.\n"
        "2. Read `MANIFEST.md` (or `manifest.json`) in that folder and check the creation time, "
        "each repo's commit, its sync status and its zip SHA-256.\n"
        "3. Read files directly under `repos/<repo>/<path>`, or download `zips/<repo>.zip` and "
        "verify its SHA-256 against the manifest before analysing it.\n\n"
        "Scope: the default branch of each included repository (a local default branch that is "
        "ahead of its remote is exported as-is). Unmerged feature branches, linked worktrees and "
        "repositories excluded by policy are not in the snapshot; check the Git host for those.\n"
    )


def _mib(n: int) -> str:
    return f"{n / (1024 * 1024):.2f}"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").replace("\r", " ").strip()


def totals(repos: list[RepoResult], *, include_tree: bool = True) -> dict[str, int]:
    ok = [r for r in repos if r.exported]
    raw = sum(r.raw_bytes for r in ok)
    zipped = sum(r.zip_bytes for r in ok)
    return {
        "repos_exported": len(ok),
        "files": sum(r.files for r in ok),
        "excluded_files": sum(r.excluded_files for r in ok),
        "raw_bytes": raw,
        "zip_bytes": zipped,
        "total_bytes": zipped + (raw if include_tree else 0),
    }


def render_manifest_md(m: ManifestInput, *, include_tree: bool = True) -> str:
    t = totals(m.repos, include_tree=include_tree)
    ok = [r for r in m.repos if r.exported]
    bad = [r for r in m.repos if not r.exported]
    lines = [
        f"# Snapshot {m.snapshot_name}",
        "",
        f"- Created (UTC): {m.created_at_utc:%Y-%m-%dT%H:%M:%SZ}",
        f"- Tool: {TOOL} {__version__}",
        f"- Repositories exported: {t['repos_exported']} "
        f"({t['files']} files, {t['excluded_files']} excluded, "
        f"{_mib(t['raw_bytes'])} MiB raw, {_mib(t['zip_bytes'])} MiB zipped)",
        "",
        consumer_block().rstrip(),
        "",
        "## Repositories",
        "",
        "| Repo | Ref | Commit | Date | Files | Excluded | Raw MiB | Zip MiB | Remote "
        "| Latest Subject | Zip SHA-256 | Sync Status |",
        "|---|---|---|---|---:|---:|---:|---:|---|---|---|---|",
    ]
    for r in sorted(ok, key=lambda x: x.name):
        lines.append(
            f"| {_cell(r.name)} | {_cell(r.export_ref)} | {r.commit_sha[:12]} | {r.commit_date} "
            f"| {r.files} | {r.excluded_files} | {_mib(r.raw_bytes)} | {_mib(r.zip_bytes)} "
            f"| {_cell(r.remote_url)} | {_cell(r.latest_subject)} | {r.zip_sha256 or ''} "
            f"| {r.sync_status} |"
        )
    filtered = [r for r in ok if r.export_exclude_paths]
    if filtered:
        lines += ["", "## Export path exclusions", ""]
        for r in filtered:
            lines.append(
                f"- {_cell(r.name)}: {_cell(', '.join(r.export_exclude_paths))} "
                f"({r.excluded_files} total files excluded)"
            )
    if bad or m.excluded or m.warnings:
        lines += ["", "## Skipped, failed and warnings", ""]
        for r in sorted(bad, key=lambda x: x.name):
            lines.append(f"- {_cell(r.name)}: {r.export_status} ({_cell(r.error or 'no detail')})")
        for name, reason in sorted(m.excluded):
            lines.append(f"- {_cell(name)}: excluded ({_cell(reason)})")
        for w in m.warnings:
            lines.append(f"- warning: {_cell(w)}")
    attention = [r for r in ok if r.sync_status.startswith(("NEEDS_HUMAN", "LOCKED", "SYNC_ERROR"))]
    if attention:
        lines += ["", "## Repositories that need attention", ""]
        for r in sorted(attention, key=lambda x: x.name):
            lines.append(f"- {_cell(r.name)}: {r.sync_status} ({_cell(r.sync_detail)})")
    return "\n".join(lines) + "\n"


def render_manifest_json(m: ManifestInput, *, include_tree: bool = True) -> str:
    doc = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_name": m.snapshot_name,
        "created_at_utc": f"{m.created_at_utc:%Y-%m-%dT%H:%M:%SZ}",
        "tool": TOOL,
        "tool_version": __version__,
        "totals": totals(m.repos, include_tree=include_tree),
        "repos": [r.model_dump() for r in sorted(m.repos, key=lambda x: x.name) if r.exported],
        "failed": [
            {"name": r.name, "export_status": r.export_status, "error": r.error}
            for r in sorted(m.repos, key=lambda x: x.name)
            if not r.exported
        ],
        "excluded": [{"name": n, "reason": why} for n, why in sorted(m.excluded)],
        "warnings": m.warnings,
    }
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def render_marker(snapshot_name: str, created: datetime) -> str:
    return (
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "tool": TOOL,
                "tool_version": __version__,
                "snapshot_name": snapshot_name,
                "created_at_utc": f"{created:%Y-%m-%dT%H:%M:%SZ}",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_snapshot_metadata(cfg: SnapshotConfig, snapshot: Path, manifest: ManifestInput) -> None:
    include_tree = cfg.export.emit_browsable_tree
    snapshot.mkdir(parents=True, exist_ok=True)
    documents = {
        cfg.retention.managed_marker: render_marker(
            manifest.snapshot_name, manifest.created_at_utc
        ),
        "MANIFEST.md": render_manifest_md(manifest, include_tree=include_tree),
    }
    if cfg.export.emit_json_manifest:
        documents["manifest.json"] = render_manifest_json(manifest, include_tree=include_tree)
    for name, text in documents.items():
        path = snapshot / name
        if not path.is_file() or path.read_text("utf-8") != text:
            atomic_write_text(path, text, mode=0o644)


def render_latest_pointer(
    snapshot_name: str, created: datetime, repo_count: int, manifest_json_sha256: str
) -> str:
    return (
        "# Latest snapshot\n\n"
        f"- Active snapshot folder: `{snapshot_name}/`\n"
        f"- Created (UTC): {created:%Y-%m-%dT%H:%M:%SZ}\n"
        f"- Repositories: {repo_count}\n"
        f"- manifest.json SHA-256: {manifest_json_sha256}\n\n" + consumer_block()
    )
