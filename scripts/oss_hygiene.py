#!/usr/bin/env python3
"""Fail if any tracked file carries private tracker ids, host or session names, or personal paths.

Usage: ``python scripts/oss_hygiene.py [ROOT]`` (ROOT defaults to the current directory and
must be a Git work tree). Exit 0 when clean, 1 when anything matches, 2 on usage errors.

The denylist is assembled from fragments so this file never contains the strings it forbids.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path


def _alt(*words: str) -> str:
    return "|".join(re.escape(w) for w in words)


PATTERNS: dict[str, re.Pattern[str]] = {
    "internal tracker id": re.compile(r"\b(?:" + "AI" + "H|S" + "W|D" + r"ED)-[A-Za-z0-9]+"),
    "private host or session name": re.compile(
        _alt(
            "fw" + "-lnx",
            "sw" + "-mac",
            "acn" + "-",
            "framework" + "-26",
            "aih" + "-fw",
            "sem" + "-kg",
            "cpp" + "-ec2",
            "b" + "ms-",
            "accen" + "ture",
            "serg" + "ei",
        ),
        re.IGNORECASE,
    ),
    "personal path": re.compile(
        r"/home/(?!user\b)[A-Za-z0-9_.-]+|/Users/(?!example\b)[A-Za-z0-9_.-]+"
        r"|[A-Za-z]:\\Users\\[A-Za-z0-9_.-]+"
    ),
}


# The one public place the owner handle belongs: this project's own GitHub URLs.
PUBLIC_REPO_URL = re.compile(
    r"https://github\.com/" + "serg" + "eiwallace/repo-snapshot(?:/[\\w./-]*)?"
)


def tracked_files(root: Path) -> list[Path]:
    res = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        raise SystemExit(f"error: {root} is not a Git work tree")
    return [root / n.decode() for n in res.stdout.split(b"\0") if n]


def scan(root: Path) -> list[str]:
    findings: list[str] = []
    for path in tracked_files(root):
        if not path.is_file() or path.is_symlink():
            continue
        data = path.read_bytes()
        if b"\0" in data[:4096]:
            continue
        rel = path.relative_to(root).as_posix()
        for label, pat in PATTERNS.items():
            for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                if pat.search(PUBLIC_REPO_URL.sub("", line)):
                    findings.append(f"{rel}:{n}: {label}")
    return findings


def main(argv: list[str]) -> int:
    if len(argv) > 1:
        print(__doc__, file=sys.stderr)
        return 2
    root = Path(argv[0] if argv else ".").resolve()
    findings = scan(root)
    for f in findings:
        print(f)
    print(f"oss-hygiene: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
