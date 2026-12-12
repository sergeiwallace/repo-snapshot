"""CLI foundation seam: exit codes, logging, redaction, run index, locks, subprocess helper.

Everything here follows one contract so it can later be swapped for a shared CLI
foundation package without changing a flag, config key, log path or exit code.
Nothing in this module reads or prints credential files.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from .config import LoggingConfig

CLI_NAME = "repo-snapshot"
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_FATAL = 3
EXIT_PARTIAL = 10
EXIT_CONFIG = 78

TRACE = 5
logging.addLevelName(TRACE, "TRACE")


def _register_trace_level() -> None:
    """Teach stdlib logging and structlog the ``trace`` level (numeric 5)."""
    import structlog.stdlib

    structlog.stdlib.LEVEL_TO_NAME[TRACE] = "trace"
    if not hasattr(logging.Logger, "trace"):
        logging.Logger.trace = (  # type: ignore[attr-defined]
            lambda self, msg, *a, **k: self.log(TRACE, msg, *a, **k)
        )


# ---------------------------------------------------------------------------
# errors and small helpers
# ---------------------------------------------------------------------------


class ConfigError(Exception):
    """Configuration or invocation error; maps to exit 78."""

    def __init__(self, message: str, *, key: str | None = None, source: str | None = None):
        super().__init__(message)
        self.key = key
        self.source = source


class RunFatal(Exception):
    """A run-fatal runtime, remote or policy error; maps to exit 3."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def xdg_state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")


def xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """Write ``text`` to ``path`` via a same-directory temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def which(name: str) -> str | None:
    return shutil.which(name)


# ---------------------------------------------------------------------------
# advisory locks (fcntl on POSIX, msvcrt on Windows)
# ---------------------------------------------------------------------------

try:  # pragma: no cover - platform branch
    import fcntl as _fcntl
except ImportError:  # pragma: no cover
    _fcntl = None  # type: ignore[assignment]
    import msvcrt as _msvcrt  # type: ignore[import-not-found]


def try_lock(fd: int, *, shared: bool = False) -> bool:
    """Take a non-blocking advisory lock on ``fd``; return ``False`` if it is held."""
    if _fcntl is not None:
        try:
            _fcntl.flock(fd, (_fcntl.LOCK_SH if shared else _fcntl.LOCK_EX) | _fcntl.LOCK_NB)
        except OSError:
            return False
        return True
    try:  # pragma: no cover - Windows
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        return True
    except OSError:  # pragma: no cover
        return False


def unlock(fd: int) -> None:
    if _fcntl is not None:
        with contextlib.suppress(OSError):
            _fcntl.flock(fd, _fcntl.LOCK_UN)
    else:  # pragma: no cover - Windows
        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)


class FileLock:
    """Single-instance lock backed by an advisory lock on a file."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self, wait_seconds: float = 0) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + wait_seconds
        while not try_lock(fd):
            if time.monotonic() >= deadline:
                os.close(fd)
                return False
            time.sleep(0.2)
        self._fd = fd
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        return True

    def release(self) -> None:
        if self._fd is not None:
            unlock(self._fd)
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> FileLock:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def lock_is_held(path: Path) -> bool:
    """Probe a lock file without keeping it."""
    if not path.exists():
        return False
    fd = os.open(path, os.O_RDWR)
    try:
        if try_lock(fd, shared=True):
            unlock(fd)
            return False
        return True
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# redaction
# ---------------------------------------------------------------------------

_SECRET_NAME = re.compile(r"TOKEN|SECRET|KEY|PASSWORD", re.IGNORECASE)
_BOOLISH = {"true", "false", "yes", "no", "on", "off", "none", "null"}
_PATTERNS = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
REDACTED = "[REDACTED]"


class Redactor:
    """Strip secret-looking values (env values and known token shapes) from text."""

    def __init__(self, env: Mapping[str, str] | None = None):
        env = os.environ if env is None else env
        values = {
            v
            for k, v in env.items()
            if _SECRET_NAME.search(k)
            and len(v) >= 8
            and v.lower() not in _BOOLISH
            and not re.fullmatch(r"[\d.,_+-]+", v)
        }
        self._values = sorted(values, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for value in self._values:
            if value in text:
                text = text.replace(value, REDACTED)
        for pat in _PATTERNS:
            text = pat.sub(REDACTED, text)
        return text

    def deep(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self(obj)
        if isinstance(obj, dict):
            return {k: self.deep(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.deep(v) for v in obj]
        return obj


def redact_url(url: str) -> str:
    """Drop user information, query strings and fragments from a remote URL."""
    if "://" not in url:
        return url
    return re.sub(r"(?<=://)[^/@\s]+@", "", re.split(r"[?#]", url, maxsplit=1)[0])


# ---------------------------------------------------------------------------
# logging session
# ---------------------------------------------------------------------------

PRESETS = {
    "quiet": ("warning", "trace"),
    "normal": ("info", "trace"),
    "verbose": ("debug", "trace"),
    "diagnostic": ("trace", "trace"),
}
_LEVELS = {
    "trace": TRACE,
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
    "off": logging.CRITICAL + 10,
}
_ROOT_LOGGER = "repo_snapshot"


@dataclass
class LogSession:
    run_id: str
    command: str
    paths: dict[str, Path] = field(default_factory=dict)
    handlers: list[logging.Handler] = field(default_factory=list)

    @property
    def path(self) -> Path | None:
        return self.paths.get("log") or next(iter(self.paths.values()), None)

    def close(self) -> None:
        logger = logging.getLogger(_ROOT_LOGGER)
        for h in self.handlers:
            logger.removeHandler(h)
            h.close()
        self.handlers.clear()


def log_root(cfg: LoggingConfig) -> Path:
    if cfg.files.root in ("auto", ""):
        return Path.home() / ".logs" / CLI_NAME
    return Path(os.path.expanduser(cfg.files.root))


def _redact_processor(redactor: Redactor):
    def process(_logger: Any, _name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        return {k: redactor.deep(v) for k, v in event_dict.items()}

    return process


def _open_private(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def start_logging(
    cfg: LoggingConfig,
    command: str,
    *,
    preset: str = "normal",
    console_stream: str | None = None,
    env: Mapping[str, str] | None = None,
) -> LogSession:
    """Configure structlog over stdlib logging and open the per-run log file(s).

    The console handler always writes to ``stderr`` unless ``console_stream`` says
    otherwise, so ``stdout`` stays clean for ``--json`` output and MCP JSON-RPC frames.
    """
    import structlog

    _register_trace_level()
    redactor = Redactor(env)
    now = utc_now()
    run_id = f"{now:%Y%m%dT%H%M%SZ}-{os.getpid()}"
    session = LogSession(run_id=run_id, command=command)

    console_level, file_level = PRESETS[preset]
    if preset == "normal":
        console_level, file_level = cfg.console.level, cfg.file.level
    shared = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        _redact_processor(redactor),
    ]
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )

    def make_formatter(renderer: Any) -> logging.Formatter:
        return structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
        )

    text_fmt = make_formatter(structlog.dev.ConsoleRenderer(colors=False))
    json_fmt = make_formatter(structlog.processors.JSONRenderer())

    logger = logging.getLogger(_ROOT_LOGGER)
    logger.propagate = False
    for h in list(logger.handlers):
        logger.removeHandler(h)
    logger.setLevel(TRACE)

    stream_name = console_stream or cfg.console.stream
    console = logging.StreamHandler(sys.stdout if stream_name == "stdout" else sys.stderr)
    console.setLevel(_LEVELS[console_level])
    console.setFormatter(text_fmt)
    logger.addHandler(console)
    session.handlers.append(console)

    if cfg.enabled and _LEVELS[file_level] < _LEVELS["off"]:
        root = log_root(cfg)
        dated = root / now.strftime(cfg.files.date_dirs)
        stem = cfg.files.name.format(cli=CLI_NAME, command=command, pid=os.getpid(), ts=now)
        for ext in cfg.files.extensions:
            path = dated / f"{stem}.{ext}"
            _open_private(path)
            handler = logging.FileHandler(path, encoding="utf-8")
            handler.setLevel(_LEVELS[file_level])
            handler.setFormatter(text_fmt if ext == "log" else json_fmt)
            logger.addHandler(handler)
            session.handlers.append(handler)
            session.paths[ext] = path
            _index_run(root, run_id, path, ext, now)
        (root / "latest").write_text(f"{session.path}\n", encoding="utf-8")
        _maybe_auto_prune(cfg, root)
    return session


def _ensure_structlog() -> None:
    import structlog

    _register_trace_level()
    if structlog.is_configured():
        return
    logging.getLogger(_ROOT_LOGGER).addHandler(logging.NullHandler())
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
    )


def get_logger(name: str | None = None) -> Any:
    """Return a structlog logger that never writes to stdout, even before ``start_logging``."""
    import structlog

    _ensure_structlog()
    return structlog.stdlib.get_logger(f"{_ROOT_LOGGER}.{name}" if name else _ROOT_LOGGER)


def trace(log: Any, event: str, **kw: Any) -> None:
    log.log(TRACE, event, **kw)


# -- run index and pruning ---------------------------------------------------


def _index_run(root: Path, run_id: str, path: Path, ext: str, now: datetime) -> None:
    entry = {
        "run_id": run_id,
        "path": str(path),
        "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pid": os.getpid(),
        "ext": ext,
        "schema_version": 1,
    }
    index = root / ".runs.jsonl"
    fd = os.open(index, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        deadline = time.monotonic() + 5
        while not try_lock(fd):
            if time.monotonic() > deadline:
                break
            time.sleep(0.05)
        os.write(fd, (json.dumps(entry, sort_keys=True) + "\n").encode())
        unlock(fd)
    finally:
        os.close(fd)


def read_run_index(root: Path) -> list[dict[str, Any]]:
    index = root / ".runs.jsonl"
    if not index.is_file():
        return []
    rows = []
    for line in index.read_text(encoding="utf-8").splitlines():
        with contextlib.suppress(json.JSONDecodeError):
            row = json.loads(line)
            if isinstance(row, dict) and "path" in row:
                rows.append(row)
    return rows


def prune_logs(cfg: LoggingConfig, *, dry_run: bool = False) -> list[Path]:
    """Delete the oldest indexed log files beyond the retention budget.

    Only regular files named in ``.runs.jsonl`` and located under the log root are
    ever removed; the newest ``keep_newest`` runs are always kept.
    """
    from .config import parse_percent, parse_size

    root = log_root(cfg)
    index = root / ".runs.jsonl"
    if not index.is_file():
        return []
    rt = cfg.retention
    root_resolved = root.resolve()
    rows = sorted(read_run_index(root), key=lambda r: (r.get("created_at", ""), r["path"]))
    live: list[tuple[dict[str, Any], Path, int]] = []
    for row in rows:
        p = Path(row["path"])
        if p.is_file() and not p.is_symlink() and root_resolved in p.resolve().parents:
            live.append((row, p, p.stat().st_size))
    total = sum(s for _, _, s in live)
    limit = parse_size(rt.max_total_size)
    target = int(limit * parse_percent(rt.prune_to))
    usage = shutil.disk_usage(root)
    pressure = usage.free / usage.total < parse_percent(rt.keep_free)
    protected = {id(item) for item in live[-rt.keep_newest :]}
    victims: list[Path] = []
    if total > limit or pressure:
        for item in live:
            if total <= target and not pressure:
                break
            if id(item) in protected:
                continue
            victims.append(item[1])
            total -= item[2]
            if pressure and total <= target:
                break
    if dry_run or not victims:
        return victims
    fd = os.open(index, os.O_RDWR)
    try:
        if not try_lock(fd):
            return []
        for v in victims:
            with contextlib.suppress(OSError):
                v.unlink()
        gone = {str(v) for v in victims}
        kept = [r for r in read_run_index(root) if r["path"] not in gone]
        atomic_write_text(index, "".join(json.dumps(r, sort_keys=True) + "\n" for r in kept))
        unlock(fd)
    finally:
        os.close(fd)
    return victims


def _maybe_auto_prune(cfg: LoggingConfig, root: Path) -> None:
    from .config import parse_duration_seconds

    if not cfg.retention.enabled:
        return
    stamp = root / ".last-prune-check"
    every = parse_duration_seconds(cfg.retention.check_frequency)
    with contextlib.suppress(OSError):
        if stamp.exists() and time.time() - stamp.stat().st_mtime < every:
            return
        stamp.write_text(utc_now().isoformat(), encoding="utf-8")
        prune_logs(cfg)


# ---------------------------------------------------------------------------
# subprocess helper
# ---------------------------------------------------------------------------


@dataclass
class CmdResult:
    argv: list[str]
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    @property
    def out(self) -> str:
        return self.stdout.decode("utf-8", "replace").strip()

    @property
    def err(self) -> str:
        return self.stderr.decode("utf-8", "replace").strip()


def _kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        if os.name == "posix":
            os.killpg(pid, signal.SIGKILL)
        else:  # pragma: no cover
            os.kill(pid, signal.SIGTERM)


def _wrap_nice(argv: list[str], nice: int) -> list[str]:
    if nice > 0 and os.name == "posix":
        nice_bin = shutil.which("nice")
        if nice_bin:
            return [nice_bin, "-n", str(nice), *argv]
    return argv


async def run_cmd(
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    nice: int = 0,
    stdout_path: Path | None = None,
) -> CmdResult:
    """Run ``argv`` (never through a shell) with closed stdin and a hard timeout.

    On timeout the whole process group is killed by its pgid. ``stdout_path`` streams
    stdout to a file instead of memory.
    """
    full_env = dict(os.environ)
    full_env.update(env or {})
    sink: Any = asyncio.subprocess.PIPE
    handle = None
    if stdout_path is not None:
        handle = stdout_path.open("wb")
        sink = handle
    try:
        proc = await asyncio.create_subprocess_exec(
            *_wrap_nice(argv, nice),
            cwd=cwd,
            env=full_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=sink,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
    except (FileNotFoundError, PermissionError) as exc:
        if handle:
            handle.close()
        return CmdResult(argv, 127, b"", f"cannot execute {argv[0]}: {exc}".encode())
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return CmdResult(argv, proc.returncode or 0, out or b"", err or b"")
    except TimeoutError:
        _kill_group(proc.pid)
        with contextlib.suppress(Exception):
            await proc.communicate()
        return CmdResult(argv, 124, b"", f"timed out after {timeout}s".encode(), timed_out=True)
    finally:
        if handle:
            handle.close()


def run_cmd_sync(
    argv: list[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    input_bytes: bytes | None = None,
) -> CmdResult:
    full_env = dict(os.environ)
    full_env.update(env or {})
    try:
        cp = subprocess.run(  # noqa: S603 - argv list, shell=False
            argv,
            env=full_env,
            input=input_bytes,
            stdin=None if input_bytes is not None else subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        return CmdResult(argv, 127, b"", f"cannot execute {argv[0]}: {exc}".encode())
    except subprocess.TimeoutExpired as exc:
        partial = exc.stderr if isinstance(exc.stderr, bytes) else b""
        msg = f"timed out after {timeout}s".encode()
        if partial:
            msg += b"; last output: " + partial[-400:]
        return CmdResult(argv, 124, b"", msg, timed_out=True)
    return CmdResult(argv, cp.returncode, cp.stdout, cp.stderr)


@contextlib.contextmanager
def bound_context(**kw: Any) -> Iterator[None]:
    """Bind structlog context vars (e.g. ``repo=name``) for the duration of a block."""
    import structlog

    tokens = structlog.contextvars.bind_contextvars(**kw)
    try:
        yield
    finally:
        structlog.contextvars.reset_contextvars(**tokens)
