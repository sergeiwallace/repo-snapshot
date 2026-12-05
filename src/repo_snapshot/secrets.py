"""Two-layer secret pre-flight: filename guard (always on) plus a ``gitleaks`` content scan.

Findings carry only the repo-relative file path and the rule id. Secret values are never
read into a result, a log line or an exception message: ``gitleaks`` is run with
``--redact`` and only the ``RuleID``/``File`` fields of its report are kept.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import shutil
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from ._foundation import Redactor, run_cmd
from .config import SecretScanConfig
from .gitleaks_builtin_rules import BUILTIN_RULE_IDS

CLEAN = "CLEAN"
BLOCKED = "BLOCKED"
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


@dataclass(frozen=True)
class SecretFinding:
    file: str
    rule: str
    layer: str  # "filename" or "gitleaks"
    line: int = 0

    def __str__(self) -> str:
        where = f"{self.file}:{self.line}" if self.line else self.file
        return f"{self.layer}:{self.rule} in {where}"


@dataclass
class ScanResult:
    status: str
    findings: list[SecretFinding] = field(default_factory=list)
    detail: str = ""
    warning: str = ""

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

    A finding is dropped only when its fingerprint ``<repo>:<file>:<rule>:<line>`` is listed in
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
    if findings:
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
    report = report_dir / "report.json"
    try:
        res = await run_cmd(
            [
                scanner_path,
                "detect",
                "--no-git",
                "--source",
                str(tree),
                "--redact",
                "--no-banner",
                "--exit-code",
                "1",
                "--report-format",
                "json",
                "--report-path",
                str(report),
            ],
            timeout=cfg.timeout_seconds,
            nice=nice,
        )
        if res.ok:
            return ScanResult(CLEAN)
        raw: list = []
        if report.is_file():
            try:
                parsed = json.loads(report.read_text(encoding="utf-8") or "[]")
                raw = parsed if isinstance(parsed, list) else []
            except (json.JSONDecodeError, OSError):
                raw = []
        allowed = {a.fingerprint for a in cfg.allow_fingerprints}
        listed = {r for s in cfg.skip_custom_rules if s.repo == repo for r in s.rules}
        skippable = (listed & _custom_rule_ids(tree)) - BUILTIN_RULE_IDS
        n_allowed = n_skipped = 0
        for item in raw:
            if not isinstance(item, dict):
                continue
            rel = str(item.get("File", "?"))
            with contextlib.suppress(ValueError):
                rel = Path(rel).relative_to(tree).as_posix()
            rule = str(item.get("RuleID", "unknown"))
            raw_line = item.get("StartLine", 0)
            line = raw_line if isinstance(raw_line, int) and raw_line >= 1 else 0
            if line and f"{repo}:{rel}:{rule}:{line}" in allowed:
                n_allowed += 1
            elif rule in skippable:
                n_skipped += 1
            else:
                findings.append(SecretFinding(rel, rule, "gitleaks", line))
        if findings:
            return ScanResult(BLOCKED, sorted(set(findings), key=str))
        if raw:
            note = f"{repo or 'repo'}: {n_allowed} finding(s) allowed by fingerprint, "
            note += f"{n_skipped} skipped as custom privacy rules"
            return ScanResult(CLEAN, detail=note, warning=note)
        why = (
            "timed out" if res.timed_out else f"exit {res.returncode}: {Redactor()(res.err)[:200]}"
        )
        return ScanResult(ERROR, detail=f"{cfg.tool} failed ({why})")
    finally:
        shutil.rmtree(report_dir, ignore_errors=True)
