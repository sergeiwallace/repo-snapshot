"""Two-layer secret pre-flight: filename guard (always on) plus a ``gitleaks`` content scan.

Findings carry a repo-relative file path, rule id, and line metadata. ``gitleaks`` runs
with ``--redact``; matched text is never copied into results or logs.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import io
import json
import os
import shutil
import stat
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from ._foundation import run_cmd
from .config import SecretScanConfig
from .gitleaks_builtin_rules import BUILTIN_RULE_IDS

CLEAN = "CLEAN"
BLOCKED = "BLOCKED"
SCRUBBED = "SCRUBBED"
ERROR = "ERROR"
SKIPPED = "SKIPPED"

SECRET_FILENAME_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    ".credentials.json",
    "auth.json",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
)
_METADATA_REPORT = (
    "[{{range $i, $f := .}}{{if $i}},{{end}}"
    '{{dict "File" $f.File "RuleID" $f.RuleID "StartLine" $f.StartLine '
    '"EndLine" $f.EndLine | toJson}}{{end}}]'
)


@dataclass(frozen=True)
class SecretFinding:
    file: str
    rule: str
    layer: str  # "filename" or "gitleaks"
    line: int = 0
    line_hash: str = ""
    end_line: int = 0

    def __str__(self) -> str:
        where = f"{self.file}:{self.line}" if self.line else self.file
        hashed = f" (line hash {self.line_hash})" if self.line_hash else ""
        return f"{self.layer}:{self.rule} in {where}{hashed}"


def line_hash(text: str) -> str:
    """The 12-hex key an allowed fingerprint ends in: the flagged line's text, ends trimmed.

    A hash survives edits elsewhere in the file, where a line number did not. It is a
    truncated SHA-256 of the line, so a real credential's line is not recoverable from it.
    """
    return hashlib.sha256(text.strip().encode("utf-8", "replace")).hexdigest()[:12]


def _flagged_line_hash(
    tree: Path, rel: str, line: int, end: int, cache: dict[str, list[str]]
) -> str:
    if not line:
        return ""
    if rel not in cache:
        try:
            cache[rel] = (tree / rel).read_bytes().decode("utf-8", "replace").split("\n")
        except OSError:
            cache[rel] = []
    lines = cache[rel]
    return line_hash("\n".join(lines[line - 1 : end])) if end <= len(lines) else ""


@dataclass
class ScanResult:
    status: str
    findings: list[SecretFinding] = field(default_factory=list)
    detail: str = ""
    warning: str = ""
    dropped_files: int = 0
    bytes_delta: int = 0

    def summary(self) -> str:
        if self.findings:
            shown = "; ".join(str(f) for f in self.findings[:5])
            more = f" (+{len(self.findings) - 5} more)" if len(self.findings) > 5 else ""
            return shown + more
        return self.detail


def filename_findings(rel_paths) -> list[SecretFinding]:
    out = []
    for rel in rel_paths:
        base = rel.rsplit("/", 1)[-1].lower()
        for pat in SECRET_FILENAME_PATTERNS:
            if fnmatch.fnmatchcase(base, pat):
                out.append(SecretFinding(rel, f"secret-filename:{pat}", "filename"))
                break
    return out


def _custom_rule_ids(tree: Path) -> frozenset[str]:
    """Rule ids the repo's own ``.gitleaks.toml`` defines: the only ones a skip may name."""
    try:
        data = tomllib.loads((tree / ".gitleaks.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return frozenset()
    rules = data.get("rules")
    if not isinstance(rules, list):
        return frozenset()
    return frozenset(
        str(r["id"]) for r in rules if isinstance(r, dict) and isinstance(r.get("id"), str)
    )


def _tree_files(tree: Path):
    for dirpath, _dirs, files in os.walk(tree):
        for f in files:
            yield (Path(dirpath) / f).relative_to(tree).as_posix()


def _finding_path(tree: Path, rel: str) -> Path | None:
    relative = Path(rel)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    path = tree / relative
    return path if path.is_file() and path.resolve() == tree.resolve() / relative else None


def scrub_findings(
    tree: Path, findings: list[SecretFinding], *, drop_files: bool = False
) -> tuple[int, int] | None:
    """Repair the private export tree; return dropped files and the change in raw bytes."""
    by_file: dict[str, list[SecretFinding]] = {}
    for finding in findings:
        by_file.setdefault(finding.file, []).append(finding)

    dropped = bytes_delta = 0
    with tempfile.TemporaryDirectory(dir=tree.parent) as tmp:
        replacement = Path(tmp) / "replacement"
        for rel, entries in by_file.items():
            path = _finding_path(tree, rel)
            if path is None:
                return None
            if any(f.layer == "filename" for f in entries):
                bytes_delta -= path.stat().st_size
                path.unlink()
                dropped += 1
                continue

            original = path.read_bytes()
            lines = io.BytesIO(original).readlines()
            for f in entries:
                end = f.end_line or f.line
                if not 1 <= f.line <= end <= len(lines) or not f.rule.isprintable():
                    return None
                placeholder = f"[SCRUBBED by repo-snapshot: {f.rule}]".encode()
                for i in range(f.line - 1, end):
                    ending = lines[i][len(lines[i].rstrip(b"\r\n")) :]
                    lines[i] = placeholder + ending
            if drop_files:
                path.unlink()
                dropped += 1
                bytes_delta -= len(original)
                continue
            scrubbed = b"".join(lines)
            if scrubbed != original:
                replacement.write_bytes(scrubbed)
                replacement.chmod(stat.S_IMODE(path.stat().st_mode))
                replacement.replace(path)
                bytes_delta += len(scrubbed) - len(original)
    return dropped, bytes_delta


async def scrub_staged_repo(
    tree: Path,
    scan: ScanResult,
    cfg: SecretScanConfig,
    *,
    scanner_path: str | None,
    nice: int,
    repo: str,
) -> ScanResult:
    """Rescan after each edit, dropping persistent files only in the private staging tree."""
    edited: set[SecretFinding] = set()
    dropped = bytes_delta = 0
    warnings = set()
    for drop_files in (False, False, True):
        if scan.warning:
            warnings.add(scan.warning)
        try:
            result = await asyncio.to_thread(
                scrub_findings, tree, scan.findings, drop_files=drop_files
            )
        except OSError:
            break
        if result is None:
            break
        dropped += result[0]
        bytes_delta += result[1]
        edited.update(scan.findings)
        scan = await scan_staged_repo(
            tree, None, cfg, scanner_path=scanner_path, nice=nice, repo=repo
        )
        if scan.status == CLEAN:
            if scan.warning:
                warnings.add(scan.warning)
            return ScanResult(
                SCRUBBED,
                sorted(edited, key=lambda f: (f.file, f.line, f.rule)),
                warning=" | ".join(sorted(warnings)),
                dropped_files=dropped,
                bytes_delta=bytes_delta,
            )
        if scan.status == ERROR:
            break
    warnings.add(f"{repo}: scrub did not clear the findings")
    scan.warning = " | ".join(sorted(warnings))
    return scan


async def scan_staged_repo(
    tree: Path | None,
    zip_path: Path | None,
    cfg: SecretScanConfig,
    *,
    scanner_path: str | None,
    nice: int = 0,
    repo: str = "",
) -> ScanResult:
    """Scan one repo's staged output; call before anything is uploaded.

    A finding is dropped only when its fingerprint ``<repo>:<file>:<rule>:<line hash>`` is listed in
    ``cfg.allow_fingerprints``, or its rule is skipped for this repo in ``cfg.skip_custom_rules``
    and is defined by the repo's own gitleaks config. Every other finding, a built-in rule above
    all, still blocks.
    """
    findings: list[SecretFinding] = []
    if tree is not None and tree.is_dir():
        findings += filename_findings(_tree_files(tree))
    if zip_path is not None and zip_path.is_file():
        with zipfile.ZipFile(zip_path) as zf:
            findings += filename_findings(zf.namelist())
    if findings and (cfg.on_finding != "scrub" or not cfg.enabled or scanner_path is None):
        return ScanResult(BLOCKED, sorted(set(findings), key=str))

    if not cfg.enabled:
        return ScanResult(CLEAN, detail="content scan disabled")
    if tree is None or not tree.is_dir():
        return ScanResult(CLEAN, detail="no browsable tree to scan")
    if scanner_path is None:
        return ScanResult(
            CLEAN,
            detail="content scan skipped (scanner unavailable)",
            warning=f"{cfg.tool} not found; relied on the filename guard only",
        )

    report_dir = Path(tempfile.mkdtemp(prefix="rs-scan-"))
    template = report_dir / "metadata.gotmpl"
    try:
        # Redaction masks the matched secret. The metadata-only template also keeps
        # report fields such as the surrounding source fragment out of the report.
        template.write_text(_METADATA_REPORT, encoding="utf-8")
        res = await run_cmd(
            [
                scanner_path,
                "detect",
                "--no-git",
                "--source",
                str(tree),
                "--redact=100",
                "--no-banner",
                "--exit-code",
                "1",
                "--report-format",
                "template",
                "--report-template",
                str(template),
                "--report-path",
                "-",
            ],
            timeout=cfg.timeout_seconds,
            nice=nice,
        )
        if res.ok:
            return (
                ScanResult(BLOCKED, sorted(set(findings), key=str))
                if findings
                else ScanResult(CLEAN)
            )
        if res.timed_out or res.returncode != 1:
            why = "timed out" if res.timed_out else f"exit {res.returncode}"
            return ScanResult(ERROR, detail=f"{cfg.tool} failed ({why})")
        try:
            parsed = json.loads(res.out)
            raw = parsed if isinstance(parsed, list) else []
        except (json.JSONDecodeError, UnicodeError):
            raw = []
        allowed = {a.fingerprint: a for a in cfg.allow_fingerprints}
        listed = {r for s in cfg.skip_custom_rules if s.repo == repo for r in s.rules}
        skippable = (listed & _custom_rule_ids(tree)) - BUILTIN_RULE_IDS
        n_allowed = n_skipped = n_legacy = 0
        file_lines: dict[str, list[str]] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            rel = str(item.get("File", "?"))
            with contextlib.suppress(ValueError):
                rel = Path(rel).relative_to(tree).as_posix()
            rule = str(item.get("RuleID", "unknown"))
            raw_line, raw_end = item.get("StartLine"), item.get("EndLine")
            line = raw_line if type(raw_line) is int and raw_line >= 1 else 0
            end_line = raw_end if type(raw_end) is int and raw_end >= line else 0
            digest = (
                _flagged_line_hash(tree, rel, line, end_line or line, file_lines)
                if _finding_path(tree, rel)
                else ""
            )
            review = allowed.get(f"{repo}:{rel}:{rule}:{digest}") if digest else None
            if review is not None:
                n_allowed += 1
                n_legacy += not bool(review.reviewed_on)
            elif rule in skippable:
                n_skipped += 1
            else:
                findings.append(SecretFinding(rel, rule, "gitleaks", line, digest, end_line))
        note = ""
        if n_allowed or n_skipped:
            note = (
                f"{repo or 'repo'}: {n_allowed} finding(s) allowed by fingerprint, "
                f"{n_skipped} skipped as custom privacy rules"
            )
            if n_legacy:
                note += f" ({n_legacy} allowance(s) missing reviewer and date)"
        if findings:
            return ScanResult(BLOCKED, sorted(set(findings), key=str), warning=note)
        if raw and n_allowed + n_skipped == len(raw):
            return ScanResult(CLEAN, detail=note, warning=note)
        return ScanResult(ERROR, detail=f"{cfg.tool} failed (unusable report)")
    finally:
        shutil.rmtree(report_dir, ignore_errors=True)
