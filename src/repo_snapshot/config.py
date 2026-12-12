"""Pydantic v2 configuration models and the layered ``tomllib`` loader.

Layer order, lowest to highest precedence: package defaults, machine defaults
(``[logging]`` only), user config, explicit ``--config``/``REPO_SNAPSHOT_CONFIG``,
``REPO_SNAPSHOT_*`` environment overrides, then repeatable ``--set dotted.path=value``.
"""

from __future__ import annotations

import copy
import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ._foundation import ConfigError, xdg_config_home, xdg_state_home
from .gitleaks_builtin_rules import BUILTIN_RULE_IDS, GITLEAKS_BUILTIN_VERSION

SCHEMA_VERSION = 1
DEFAULT_STATE_DIR = "~/.local/state/repo-snapshot"
ENV_PREFIX = "REPO_SNAPSHOT_"
LogLevel = Literal["off", "trace", "debug", "info", "warning", "error", "critical"]


# ---------------------------------------------------------------------------
# glob / size / duration helpers (shared with discovery, export and logging)
# ---------------------------------------------------------------------------


def path_glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate a path glob to a fully anchored regex.

    ``*`` and ``?`` never cross ``/``; ``**/`` matches zero or more directories and a
    trailing ``**`` matches anything below. Raises ``ValueError`` for an empty pattern or
    an unterminated ``[`` class.
    """
    if not pattern or not pattern.strip():
        raise ValueError("glob must not be empty")
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern.startswith("**/", i):
                out.append("(?:.*/)?")
                i += 3
                continue
            if pattern.startswith("**", i):
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                raise ValueError(f"unterminated '[' in glob {pattern!r}")
            body = pattern[i + 1 : j]
            if body[:1] in "!^":
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\") + "]")
            i = j
        else:
            out.append(re.escape(c))
        i += 1
    try:
        return re.compile("".join(out), re.DOTALL)
    except re.error as exc:  # pragma: no cover - defensive
        raise ValueError(f"invalid glob {pattern!r}: {exc}") from exc


def matches_any(patterns: Sequence[re.Pattern[str]], text: str) -> bool:
    return any(p.fullmatch(text) for p in patterns)


_SIZE_UNITS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}


def parse_size(text: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([A-Za-z]*)\s*", text)
    if not m or (m.group(2) or "b").lower() not in _SIZE_UNITS:
        raise ValueError(f"invalid size {text!r} (examples: 512MiB, 2GiB)")
    return int(float(m.group(1)) * _SIZE_UNITS[(m.group(2) or "b").lower()])


def parse_percent(text: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*%\s*", text)
    if not m or not 0 <= float(m.group(1)) <= 100:
        raise ValueError(f"invalid percentage {text!r} (examples: 5%, 80%)")
    return float(m.group(1)) / 100


def parse_duration_seconds(text: str) -> int:
    m = re.fullmatch(r"\s*(\d+)\s*(second|minute|hour|day|week)s?\s*", text)
    if not m:
        raise ValueError(f"invalid duration {text!r} (examples: 1 day, 12 hours)")
    mult = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
    return int(m.group(1)) * mult[m.group(2)]


def _check_globs(values: Sequence[str]) -> list[str]:
    for v in values:
        path_glob_regex(v)
    return list(values)


def _check_repo_globs(values: dict[str, list[str]]) -> dict[str, list[str]]:
    for globs in values.values():
        _check_globs(globs)
    return values


# ---------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceConfig(_Model):
    projects_dir: str = "~/projects"
    discovery_mode: Literal["discover", "explicit"] = "discover"
    include_repos: list[str] = Field(default_factory=list)
    exclude_repos: list[str] = Field(default_factory=list)
    allowed_remote_owners: list[str] = Field(default_factory=list)
    denied_remote_patterns: list[str] = Field(default_factory=list)
    follow_symlinks: bool = False
    priority: list[str | list[str]] = Field(default_factory=list)
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    unlisted: Literal["after", "skip"] = "after"

    @field_validator("exclude_repos", "exclude")
    @classmethod
    def _globs(cls, v: list[str]) -> list[str]:
        return _check_globs(v)

    @field_validator("priority")
    @classmethod
    def _priority(cls, value: list[str | list[str]]) -> list[str | list[str]]:
        tiers = [entry if isinstance(entry, list) else [entry] for entry in value]
        names = [name for tier in tiers for name in tier]
        if any(not tier for tier in tiers) or any(not name.strip() for name in names):
            raise ValueError("priority tiers and names must be non-empty")
        if len(set(names)) != len(names):
            raise ValueError("priority repo names must be unique")
        return value

    def priority_order(self) -> dict[str, tuple[int, int]]:
        return {
            name: (tier, position)
            for tier, entry in enumerate(self.priority, 1)
            for position, name in enumerate(entry if isinstance(entry, list) else [entry])
        }


class SyncConfig(_Model):
    enabled: bool = True
    remote: str = "origin"
    fetch_prune: bool = True
    fetch_no_tags: bool = True
    fast_forward_clean_main: bool = True
    touch_worktrees: Literal[False] = False
    main_tree_lock_name: str = ""
    main_tree_lock_wait_seconds: float = Field(default=60, ge=0)
    timeout_seconds: float = Field(default=120, gt=0)
    external_sync_command: list[str] = Field(default_factory=list)

    @field_validator("main_tree_lock_name")
    @classmethod
    def _lock_name(cls, v: str) -> str:
        if v and (("/" in v) or ("\\" in v) or v in {".", ".."}):
            raise ValueError("must be a bare file name inside the git common dir")
        return v


class ExportConfig(_Model):
    emit_zips: bool = True
    emit_browsable_tree: bool = True
    emit_json_manifest: bool = True
    ref_policy: Literal["remote_or_ahead_local", "remote_only", "head_only"] = (
        "remote_or_ahead_local"
    )
    default_branches: list[str] = Field(default_factory=lambda: ["main", "master"])
    staging_root: str = ""
    min_local_free_mib: int = Field(default=2048, ge=0)
    exclude_paths: list[str] = Field(default_factory=list)
    repo_exclude_paths: dict[str, list[str]] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=300, gt=0)

    _globs = field_validator("exclude_paths")(_check_globs)
    _repo_globs = field_validator("repo_exclude_paths")(_check_repo_globs)


class AllowedFingerprint(_Model):
    fingerprint: str = Field(
        pattern=r"^[^\s:*?\[\]]+:[^\s/*?\[\]][^\s*?\[\]]*:[^\s:*?\[\]]+:[0-9a-f]{12}$"
    )
    reason: str = Field(min_length=5)
    reviewer: str = ""
    reviewed_on: str = Field(default="", pattern=r"^(?:\d{4}-\d{2}-\d{2})?$")

    @model_validator(mode="after")
    def _review_metadata(self) -> Self:
        if bool(self.reviewer.strip()) != bool(self.reviewed_on):
            raise ValueError("reviewer and reviewed_on must be supplied together")
        if self.reviewed_on:
            date.fromisoformat(self.reviewed_on)
        return self


class SkippedRules(_Model):
    repo: str = Field(min_length=1, pattern=r"^[^\s:*?\[\]/]+$")
    rules: list[str] = Field(min_length=1)
    reason: str = Field(min_length=5)

    @field_validator("rules")
    @classmethod
    def _rules_are_not_builtin(cls, v: list[str]) -> list[str]:
        builtin = sorted(set(v) & BUILTIN_RULE_IDS)
        if builtin:
            raise ValueError(
                f"{builtin} are gitleaks {GITLEAKS_BUILTIN_VERSION} built-in rule ids; "
                "only a repo's own custom rule ids may be skipped"
            )
        return v


class SecretScanConfig(_Model):
    enabled: bool = True
    required: bool = True
    tool: str = "gitleaks"
    on_finding: Literal["fail_repo", "fail_run", "scrub"] = "fail_repo"
    exclude_paths: list[str] = Field(default_factory=list)
    repo_exclude_paths: dict[str, list[str]] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=120, gt=0)
    skip_custom_rules: list[SkippedRules] = Field(default_factory=list)
    allow_fingerprints: list[AllowedFingerprint] = Field(default_factory=list)

    _globs = field_validator("exclude_paths")(_check_globs)
    _repo_globs = field_validator("repo_exclude_paths")(_check_repo_globs)


class RemoteConfig(_Model):
    backend: Literal["rclone"] = "rclone"
    remote_name: str = "gdrive"
    root_path: str = "Projects"
    archive_subpath: str = "Archive/snapshots"
    snapshot_prefix: str = "snapshot-"
    timestamp_timezone: Literal["local", "utc"] = "local"
    write_latest_pointer: bool = True
    latest_pointer_filename: str = "LATEST_SNAPSHOT.md"
    transfers: int = Field(default=4, ge=1)
    checkers: int = Field(default=8, ge=1)
    tpslimit: float = Field(default=8, ge=0, allow_inf_nan=False)
    retries: int = Field(default=3, ge=0)
    low_level_retries: int = Field(default=10, ge=0)
    upload_timeout_seconds: float = Field(default=1800, gt=0)
    batch_max_files: int = Field(default=250, ge=1)
    batch_max_bytes: int = Field(default=256 * 2**20, ge=1)
    batch_timeout_seconds: float = Field(default=300, gt=0)
    batch_parallelism: int = Field(default=1, ge=1)
    batch_adaptive: bool = True
    batch_min_files: int = Field(default=1, ge=1)
    batch_min_bytes: int = Field(default=1, ge=1)
    batch_retries: int = Field(default=2, ge=0)
    bwlimit: str = ""

    @model_validator(mode="after")
    def _batch_limits(self) -> Self:
        if self.batch_min_files > self.batch_max_files:
            raise ValueError("batch_min_files must be at most batch_max_files")
        if self.batch_min_bytes > self.batch_max_bytes:
            raise ValueError("batch_min_bytes must be at most batch_max_bytes")
        return self

    @field_validator("remote_name")
    @classmethod
    def _remote_name(cls, v: str) -> str:
        if not v or ":" in v or "/" in v:
            raise ValueError("must be a bare rclone remote name without ':' or '/'")
        return v

    @field_validator("root_path", "archive_subpath")
    @classmethod
    def _rel_path(cls, v: str) -> str:
        v = v.strip("/")
        if not v or ".." in v.split("/"):
            raise ValueError("must be a non-empty relative path without '..'")
        return v

    @field_validator("snapshot_prefix")
    @classmethod
    def _prefix(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", v):
            raise ValueError("may contain only letters, digits, '.', '_' and '-'")
        return v


class RetentionConfig(_Model):
    enabled: bool = True
    archive_previous_on_promote: bool = True
    keep_daily: int = Field(default=7, ge=0)
    keep_weekly: int = Field(default=4, ge=0)
    keep_monthly: int = Field(default=3, ge=0)
    min_keep_snapshots: int = Field(default=3, ge=1)
    max_total_snapshot_gib: float = Field(default=50.0, ge=0)
    min_remote_free_gib: float = Field(default=100.0, ge=0)
    protect_last_known_good: Literal[True] = True
    managed_marker: str = ".repo-snapshot-managed"


class ExecutionConfig(_Model):
    max_workers: int = Field(default=4, ge=1, le=64)
    repo_parallelism: int = Field(default=4, ge=1, le=64)
    nice: int = Field(default=19, ge=0, le=19)
    lock_wait_seconds: float = Field(default=0, ge=0)
    state_dir: str = DEFAULT_STATE_DIR

    @model_validator(mode="before")
    @classmethod
    def _legacy_parallelism(cls, value: Any) -> Any:
        if isinstance(value, dict) and "repo_parallelism" not in value and "max_workers" in value:
            return {**value, "repo_parallelism": value["max_workers"]}
        return value


WorkerId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")]


class WorkerConfig(_Model):
    ssh: str = Field(default="local", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.@-]*$")
    max_jobs: int = Field(default=1, ge=1, le=64)
    repos: list[str] = Field(default_factory=list)


class DistributeConfig(_Model):
    workers: dict[WorkerId, WorkerConfig] = Field(default_factory=dict)
    worker_timeout_seconds: float = Field(default=14400, gt=0)

    @field_validator("workers")
    @classmethod
    def _distinct_hosts(cls, workers: dict[str, WorkerConfig]) -> dict[str, WorkerConfig]:
        if len({worker.ssh for worker in workers.values()}) != len(workers):
            raise ValueError("each worker must have a distinct SSH destination")
        return workers


class LogConsoleConfig(_Model):
    level: LogLevel = "info"
    stream: Literal["stderr", "stdout"] = "stderr"


class LogFileConfig(_Model):
    level: LogLevel = "trace"


class LogFilesConfig(_Model):
    root: str = "auto"
    date_dirs: str = "%Y/%m/%d"
    name: str = "{cli}-{command}-{pid}-{ts:%Y%m%dT%H%M%SZ}"
    extensions: list[Literal["log", "jsonl"]] = Field(default_factory=lambda: ["log"])
    require_timestamp: bool = True

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        try:
            v.format(cli="x", command="y", pid=1, ts=__import__("datetime").datetime.now())
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(f"invalid log name template: {exc}") from exc
        if "/" in v or "\\" in v:
            raise ValueError("log name template must not contain path separators")
        return v


class LogRetentionConfig(_Model):
    enabled: bool = True
    max_total_size: str = "512MiB"
    keep_free: str = "5%"
    prune_to: str = "80%"
    keep_newest: int = Field(default=30, ge=1)
    check_frequency: str = "1 day"

    @field_validator("max_total_size")
    @classmethod
    def _size(cls, v: str) -> str:
        parse_size(v)
        return v

    @field_validator("keep_free", "prune_to")
    @classmethod
    def _pct(cls, v: str) -> str:
        parse_percent(v)
        return v

    @field_validator("check_frequency")
    @classmethod
    def _freq(cls, v: str) -> str:
        parse_duration_seconds(v)
        return v


class LoggingConfig(_Model):
    enabled: bool = True
    scope: Literal["machine"] = "machine"
    console: LogConsoleConfig = Field(default_factory=LogConsoleConfig)
    file: LogFileConfig = Field(default_factory=LogFileConfig)
    files: LogFilesConfig = Field(default_factory=LogFilesConfig)
    retention: LogRetentionConfig = Field(default_factory=LogRetentionConfig)


class McpConfig(_Model):
    enabled: bool = True
    expose: list[
        Literal[
            "snapshot_run",
            "snapshot_sync",
            "snapshot_archive",
            "snapshot_status",
            "snapshot_doctor",
        ]
    ] = Field(
        default_factory=lambda: [
            "snapshot_run",
            "snapshot_sync",
            "snapshot_archive",
            "snapshot_status",
            "snapshot_doctor",
        ]
    )
    transports: list[Literal["stdio", "streamable-http"]] = Field(default_factory=lambda: ["stdio"])
    http_bind: str = "127.0.0.1"
    allowed_origins: list[str] = Field(default_factory=list)
    call_timeout_seconds: float = Field(default=3600, gt=0)


class SnapshotConfig(_Model):
    schema_version: Literal[1] = SCHEMA_VERSION
    source: SourceConfig = Field(default_factory=SourceConfig)
    sync: SyncConfig = Field(default_factory=SyncConfig)
    export: ExportConfig = Field(default_factory=ExportConfig)
    secret_scan: SecretScanConfig = Field(default_factory=SecretScanConfig)
    remote: RemoteConfig = Field(default_factory=RemoteConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    distribute: DistributeConfig = Field(default_factory=DistributeConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)

    # -- derived paths -----------------------------------------------------
    @property
    def projects_dir(self) -> Path:
        return Path(os.path.expanduser(self.source.projects_dir))

    @property
    def state_dir(self) -> Path:
        raw = self.execution.state_dir
        if raw == DEFAULT_STATE_DIR:
            return xdg_state_home() / "repo-snapshot"
        return Path(os.path.expanduser(raw))

    @property
    def remote_root(self) -> str:
        return f"{self.remote.remote_name}:{self.remote.root_path}"

    @property
    def remote_archive(self) -> str:
        return f"{self.remote_root}/{self.remote.archive_subpath}"


# ---------------------------------------------------------------------------
# layered loader
# ---------------------------------------------------------------------------


def default_template_text() -> str:
    return (
        resources.files("repo_snapshot")
        .joinpath("defaults", "repo-snapshot.template.toml")
        .read_text(encoding="utf-8")
    )


def user_config_path() -> Path:
    return xdg_config_home() / "repo-snapshot" / "config.toml"


def machine_defaults_path() -> Path:
    return xdg_state_home() / "aicli-foundation" / "machine-defaults.toml"


def _read_toml(path: Path, layer: str) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}", source=layer) from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"malformed TOML in {path}: {exc}", source=layer) from exc
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}", source=layer) from exc


def _merge(
    base: dict[str, Any],
    top: Mapping[str, Any],
    layer: str,
    origins: dict[str, str],
    prefix: str = "",
) -> None:
    for key, value in top.items():
        dotted = f"{prefix}{key}"
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            origins[dotted] = layer
            _merge(base[key], value, layer, origins, dotted + ".")
        else:
            base[key] = copy.deepcopy(dict(value) if isinstance(value, Mapping) else value)
            origins[dotted] = layer


def parse_scalar(raw: str) -> Any:
    try:
        return tomllib.loads(f"v = {raw}")["v"]
    except tomllib.TOMLDecodeError:
        return raw


def _set_dotted(target: dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    if not all(parts):
        raise ConfigError(f"invalid key path {dotted!r}", key=dotted)
    node = target
    for part in parts[:-1]:
        nxt = node.setdefault(part, {})
        if not isinstance(nxt, dict):
            raise ConfigError(f"key {part!r} in {dotted!r} is not a table", key=dotted)
        node = nxt
    node[parts[-1]] = value


def env_overrides(env: Mapping[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, raw in env.items():
        if not name.startswith(ENV_PREFIX) or name == "REPO_SNAPSHOT_CONFIG":
            continue
        dotted = ".".join(p.lower() for p in name[len(ENV_PREFIX) :].split("__"))
        _set_dotted(out, dotted, parse_scalar(raw))
    return out


def set_overrides(items: Sequence[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            raise ConfigError(f"--set expects dotted.path=value, got {item!r}", key=item)
        dotted, raw = item.split("=", 1)
        _set_dotted(out, dotted.strip(), parse_scalar(raw))
    return out


def _origin_for(loc: tuple[Any, ...], origins: dict[str, str]) -> str | None:
    parts = [str(p) for p in loc]
    while parts:
        hit = origins.get(".".join(parts))
        if hit:
            return hit
        parts.pop()
    return None


def load_layers(
    explicit: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    overrides: Sequence[str] = (),
    include_env_and_flags: bool = True,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return the merged raw dict and a map of dotted key -> originating layer."""
    env = os.environ if env is None else env
    origins: dict[str, str] = {}
    merged: dict[str, Any] = {}
    _merge(merged, tomllib.loads(default_template_text()), "package defaults", origins)

    machine = machine_defaults_path()
    if machine.is_file():
        data = _read_toml(machine, f"machine defaults ({machine})")
        if "logging" in data:
            _merge(merged, {"logging": data["logging"]}, f"machine defaults ({machine})", origins)

    user = user_config_path()
    if user.is_file():
        _merge(merged, _read_toml(user, f"user config ({user})"), f"user config ({user})", origins)

    chosen = explicit or env.get("REPO_SNAPSHOT_CONFIG") or None
    if chosen:
        path = Path(os.path.expanduser(str(chosen)))
        layer = f"config file ({path})"
        _merge(merged, _read_toml(path, layer), layer, origins)

    if include_env_and_flags:
        _merge(merged, env_overrides(env), "environment (REPO_SNAPSHOT_*)", origins)
        _merge(merged, set_overrides(overrides), "--set", origins)
    return merged, origins


def validate_config(merged: dict[str, Any], origins: dict[str, str]) -> SnapshotConfig:
    try:
        return SnapshotConfig.model_validate(merged)
    except ValidationError as exc:
        err = exc.errors()[0]
        loc = tuple(err["loc"])
        dotted = ".".join(str(p) for p in loc)
        layer = _origin_for(loc, origins)
        kind = "unknown config key" if err["type"] == "extra_forbidden" else "invalid config value"
        detail = "" if err["type"] == "extra_forbidden" else f": {err['msg']}"
        where = f" (from {layer})" if layer else ""
        raise ConfigError(f"{kind} '{dotted}'{where}{detail}", key=dotted, source=layer) from exc


def load_config(
    explicit: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    overrides: Sequence[str] = (),
) -> SnapshotConfig:
    merged, origins = load_layers(explicit, env=env, overrides=overrides)
    return validate_config(merged, origins)


# ---------------------------------------------------------------------------
# TOML rendering for `config show`
# ---------------------------------------------------------------------------


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(f"cannot render {type(v).__name__} as TOML")


def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else _toml_value(k)


def dump_toml(data: Mapping[str, Any], _prefix: str = "") -> str:
    scalars: list[str] = []
    tables: list[tuple[str, Mapping[str, Any]]] = []
    for key, value in data.items():
        if isinstance(value, dict) and value and key != "repo_exclude_paths":
            tables.append((key, value))
        else:
            scalars.append(f"{_toml_key(key)} = {_toml_value(value)}")
    parts = ["\n".join(scalars)] if scalars else []
    for key, value in tables:
        name = f"{_prefix}{_toml_key(key)}"
        parts.append(f"[{name}]\n{dump_toml(value, name + '.')}")
    return "\n\n".join(parts)
