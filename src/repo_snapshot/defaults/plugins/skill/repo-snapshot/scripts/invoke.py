#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Forward all arguments to the installed ``repo-snapshot`` CLI."""

import shutil
import subprocess
import sys


def main() -> int:
    exe = shutil.which("repo-snapshot")
    if exe is None:
        print("repo-snapshot is not installed; run: uv tool install repo-snapshot", file=sys.stderr)
        return 3
    return subprocess.call([exe, *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
