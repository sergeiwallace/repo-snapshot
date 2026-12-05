"""Fake ``gitleaks``: flags any file containing the synthetic marker FAKE_LEAK_<8+ chars>.

Mirrors the real CLI surface used by repo-snapshot: ``detect --no-git --source DIR --redact
--no-banner --exit-code N --report-format json --report-path FILE`` and ``version``.
Reports carry only RuleID and File, never the matched text.
"""

import json
import re
import sys
from pathlib import Path

PATTERN = re.compile(rb"FAKE_LEAK_[A-Z0-9]{8,}")


def main(argv: list[str]) -> int:
    if argv[:1] in (["version"], ["--version"]):
        print("8.99.0-fake")
        return 0
    opts = {}
    it = iter(argv[1:])
    for a in it:
        if a in ("--source", "--exit-code", "--report-format", "--report-path"):
            opts[a] = next(it)
    root = Path(opts["--source"])
    findings = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and PATTERN.search(p.read_bytes()):
            findings.append({"RuleID": "fake-leak", "File": str(p)})
    if opts.get("--report-path"):
        Path(opts["--report-path"]).write_text(json.dumps(findings), encoding="utf-8")
    return int(opts.get("--exit-code", "1")) if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
