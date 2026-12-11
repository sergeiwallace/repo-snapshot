"""Recording fake ``rclone`` backed by a local directory (test double, real process).

Environment:
  FAKE_RCLONE_ROOT   directory standing in for the cloud drive (``<root>/<remote>/<path>``)
  FAKE_RCLONE_LOG    JSON-lines file; every invocation appends ``{"argv": [...]}``
  FAKE_RCLONE_FAIL   comma list of ``<command>[:expired|:notfound]`` forcing that command to fail
  FAKE_RCLONE_STDERR_EXTRA  text appended to the failure message (to test redaction)
  FAKE_RCLONE_FREE_BYTES  free space reported by ``about`` (default 30 TiB)
  FAKE_RCLONE_TIMEOUT_FILE  pause a filtered copy containing this exact path

``copy`` and ``sync`` also log ``{"transferred": [...]}`` naming the files whose content
actually moved, and ``sync`` compares content (as ``--checksum`` does), never mtimes.
"""

import fnmatch
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

VALUE_FLAGS = {
    "--max-depth",
    "--transfers",
    "--checkers",
    "--tpslimit",
    "--retries",
    "--low-level-retries",
    "--bwlimit",
    "--timeout",
    "--stats",
    "--files-from-raw",
}
LIST_FLAGS = {"--include", "--exclude"}
BOOL_FLAGS = {
    "--json",
    "--dirs-only",
    "--files-only",
    "-R",
    "--recursive",
    "--checksum",
    "-v",
    "--stats-one-line",
    "--no-traverse",
    "--stat",
}


def _wanted(rel: str, includes: list[str], excludes: list[str]) -> bool:
    def hit(pat: str) -> bool:
        pat = pat.lstrip("/")
        return rel.startswith(pat[:-2]) if pat.endswith("/**") else fnmatch.fnmatch(rel, pat)

    if any(hit(p) for p in excludes):
        return False
    return not includes or any(hit(p) for p in includes)


def _files(root: Path, includes: list[str], excludes: list[str]) -> dict[str, Path]:
    return {
        f.relative_to(root).as_posix(): f
        for f in sorted(root.rglob("*"))
        if f.is_file() and _wanted(f.relative_to(root).as_posix(), includes, excludes)
    }


def _record_transfers(names: list[str]) -> None:
    log = os.environ.get("FAKE_RCLONE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"transferred": sorted(names)}) + "\n")


def resolve(spec: str) -> Path:
    m = re.match(r"^([A-Za-z0-9_-]+):(.*)$", spec)
    if not m or spec.startswith("/"):
        return Path(spec)
    return Path(os.environ["FAKE_RCLONE_ROOT"]) / m.group(1) / m.group(2).lstrip("/")


def main(argv: list[str]) -> int:
    log = os.environ.get("FAKE_RCLONE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": argv}) + "\n")
    if not argv:
        return 1
    cmd, rest = argv[0], argv[1:]
    if cmd in ("version", "--version"):
        print("rclone v1.99.0-fake")
        return 0
    flags: dict[str, str | bool] = {}
    lists: dict[str, list[str]] = {}
    pos: list[str] = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in VALUE_FLAGS:
            flags[a] = rest[i + 1]
            i += 2
            continue
        if a in LIST_FLAGS:
            lists.setdefault(a, []).append(rest[i + 1])
            i += 2
            continue
        if a in BOOL_FLAGS:
            flags[a] = True
        else:
            pos.append(a)
        i += 1

    raw = flags.get("--files-from-raw")
    paths = sys.stdin.read().split("\n")[:-1] if raw == "-" else None
    if cmd == "copy" and paths is not None:
        log_path = os.environ.get("FAKE_RCLONE_LOG")
        if log_path:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"batch": paths}) + "\n")
        if os.environ.get("FAKE_RCLONE_TIMEOUT_FILE") in paths:
            print("injected test timeout", file=sys.stderr, flush=True)
            time.sleep(2)

    for item in filter(None, os.environ.get("FAKE_RCLONE_FAIL", "").split(",")):
        name, _, mode = item.partition(":")
        if (
            name == cmd
            or (name == "copy-batch" and cmd == "copy" and paths is not None)
            or (name == "pointer" and cmd == "rcat" and pos[0].endswith("/LATEST_SNAPSHOT.md"))
        ):
            extra = os.environ.get("FAKE_RCLONE_STDERR_EXTRA", "")
            if mode == "notfound":
                print("directory not found", extra, file=sys.stderr)
                return 3
            print(extra, file=sys.stderr)
            print(
                'Failed to create file system: couldn\'t login: oauth2: "invalid_grant" '
                '"Token has been expired or revoked."',
                file=sys.stderr,
            )
            return 1

    if cmd == "lsd":
        p = resolve(pos[0])
        if not p.is_dir():
            print("directory not found", file=sys.stderr)
            return 3
        for d in sorted(x for x in p.iterdir() if x.is_dir()):
            print(f"          -1 2026-01-01 00:00:00        -1 {d.name}")
        return 0
    if cmd == "about":
        free = int(os.environ.get("FAKE_RCLONE_FREE_BYTES", 30 * 2**40))
        print(json.dumps({"total": free + 2**30, "used": 2**30, "free": free}))
        return 0
    if cmd == "lsf":
        p = resolve(pos[0])
        if not p.is_dir():
            print("directory not found", file=sys.stderr)
            return 3
        if flags.get("-R") or flags.get("--recursive"):
            names = sorted(f.relative_to(p).as_posix() for f in p.rglob("*") if f.is_file())
        else:
            entries = sorted(p.iterdir())
            if flags.get("--dirs-only"):
                entries = [e for e in entries if e.is_dir()]
            if flags.get("--files-only"):
                entries = [e for e in entries if e.is_file()]
            names = [e.name + ("/" if e.is_dir() else "") for e in entries]
        print("\n".join(names))
        return 0
    includes, excludes = lists.get("--include", []), lists.get("--exclude", [])
    if cmd == "lsjson":
        p = resolve(pos[0])
        if flags.get("--stat"):
            print(
                json.dumps({"IsDir": p.is_dir(), "Size": p.stat().st_size} if p.exists() else None)
            )
        else:
            print(json.dumps([{"Path": rel} for rel in _files(p, [], [])]))
        return 0
    if cmd == "copyto":
        src, dst = resolve(pos[0]), resolve(pos[1])
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.is_file() or dst.read_bytes() != src.read_bytes():
            shutil.copyfile(src, dst)
        return 0
    if cmd == "copy":
        src, dst = resolve(pos[0]), resolve(pos[1])
        moved = []
        wanted = (
            _files(src, includes, excludes)
            if paths is None
            else {rel: src / rel for rel in paths if (src / rel).is_file()}
        )
        for rel, f in wanted.items():
            if not (dst / rel).is_file() or (dst / rel).read_bytes() != f.read_bytes():
                (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, dst / rel)
                moved.append(rel)
        dst.mkdir(parents=True, exist_ok=True)
        _record_transfers(moved)
        return 0
    if cmd == "sync":
        src, dst = resolve(pos[0]), resolve(pos[1])
        dst.mkdir(parents=True, exist_ok=True)
        wanted = _files(src, includes, excludes)
        moved = []
        for rel, f in wanted.items():
            if not (dst / rel).is_file() or (dst / rel).read_bytes() != f.read_bytes():
                (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, dst / rel)
                moved.append(rel)
        for rel, f in _files(dst, [], excludes).items():
            if rel not in wanted:
                f.unlink()
        _record_transfers(moved)
        return 0
    if cmd == "size":
        p = resolve(pos[0])
        if not p.is_dir():
            print("directory not found", file=sys.stderr)
            return 3
        found = (
            _files(p, includes, excludes).values()
            if paths is None
            else [p / rel for rel in paths if (p / rel).is_file()]
        )
        print(json.dumps({"count": len(found), "bytes": sum(f.stat().st_size for f in found)}))
        return 0
    if cmd == "deletefile":
        p = resolve(pos[0])
        if not p.is_file():
            print("object not found", file=sys.stderr)
            return 3
        p.unlink()
        return 0
    if cmd == "moveto":
        src, dst = resolve(pos[0]), resolve(pos[1])
        if not src.exists():
            print("directory not found", file=sys.stderr)
            return 3
        if dst.exists():
            print("destination exists", file=sys.stderr)
            return 1
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return 0
    if cmd == "rcat":
        dst = resolve(pos[0])
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(sys.stdin.buffer.read())
        return 0
    if cmd == "mkdir":
        resolve(pos[0]).mkdir(parents=True, exist_ok=True)
        return 0
    if cmd == "cat":
        p = resolve(pos[0])
        if not p.is_file():
            print("object not found", file=sys.stderr)
            return 3
        sys.stdout.buffer.write(p.read_bytes())
        return 0
    if cmd == "purge":
        p = resolve(pos[0])
        if not p.is_dir():
            print("directory not found", file=sys.stderr)
            return 3
        shutil.rmtree(p)
        return 0
    print(f"fake rclone: unsupported command {cmd}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
