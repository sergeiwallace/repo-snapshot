"""Recording fake ``rclone`` backed by a local directory (test double, real process).

Environment:
  FAKE_RCLONE_ROOT   directory standing in for the cloud drive (``<root>/<remote>/<path>``)
  FAKE_RCLONE_LOG    JSON-lines file; every invocation appends ``{"argv": [...]}``
  FAKE_RCLONE_FAIL   comma list of ``<command>[:expired|:notfound]`` forcing that command to fail
  FAKE_RCLONE_STDERR_EXTRA  text appended to the failure message (to test redaction)
  FAKE_RCLONE_FREE_BYTES  free space reported by ``about`` (default 30 TiB)
"""

import json
import os
import re
import shutil
import sys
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
}
BOOL_FLAGS = {"--json", "--dirs-only", "--files-only", "-R", "--recursive"}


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
    pos: list[str] = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in VALUE_FLAGS:
            flags[a] = rest[i + 1]
            i += 2
            continue
        if a in BOOL_FLAGS:
            flags[a] = True
        else:
            pos.append(a)
        i += 1

    for item in filter(None, os.environ.get("FAKE_RCLONE_FAIL", "").split(",")):
        name, _, mode = item.partition(":")
        if name == cmd:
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
    if cmd == "copy":
        src, dst = Path(pos[0]), resolve(pos[1])
        shutil.copytree(src, dst, dirs_exist_ok=True)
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
