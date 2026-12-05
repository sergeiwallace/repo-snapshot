"""Generate thin per-client plugin files that launch the installed ``repo-snapshot`` CLI.

Generation computes every file in memory first, so an unknown host or an unusable output
location fails before anything is written. Nothing is ever written outside ``out``.
"""

from __future__ import annotations

from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

from . import __version__
from ._foundation import ConfigError

HOSTS = ("claude", "codex", "agy")
_SKILL_DIR = "skills/repo-snapshot"


def _templates() -> Traversable:
    return resources.files("repo_snapshot").joinpath("defaults", "plugins")


def _walk(node: Traversable, prefix: str = "") -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for child in sorted(node.iterdir(), key=lambda c: c.name):
        rel = f"{prefix}{child.name}"
        if child.is_dir():
            if child.name == "__pycache__":
                continue
            out.update(_walk(child, rel + "/"))
        else:
            out[rel] = child.read_bytes()
    return out


def check_host(host: str) -> str:
    if host not in HOSTS:
        raise ConfigError(
            f"unknown plugin host {host!r}; choose one of: {', '.join(HOSTS)}", key="--host"
        )
    return host


def template_path(host: str) -> Path:
    check_host(host)
    return Path(str(_templates().joinpath(host)))


def plan_files(host: str) -> dict[str, bytes]:
    """Return ``{relative path: bytes}`` for ``host``'s plugin directory."""
    check_host(host)
    root = _templates()
    files = {rel: data for rel, data in _walk(root.joinpath(host)).items()}
    skill = _walk(root.joinpath("skill", "repo-snapshot"))
    files.update({f"{_SKILL_DIR}/{rel}": data for rel, data in skill.items()})
    return {rel: data.replace(b"{{version}}", __version__.encode()) for rel, data in files.items()}


def generate(host: str, out: Path) -> list[Path]:
    """Write ``host``'s plugin files under ``out``; return the written paths."""
    files = plan_files(host)
    out = Path(out)
    if out.exists() and not out.is_dir():
        raise ConfigError(f"--out is not a directory: {out}", key="--out")
    written: list[Path] = []
    for rel, data in files.items():
        dest = out / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if rel.endswith("invoke.py"):
            dest.chmod(0o755)
        written.append(dest)
    return written
