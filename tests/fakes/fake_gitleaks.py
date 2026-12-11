"""Fake ``gitleaks``: flags files with the synthetic markers FAKE_LEAK_, FAKE_PRIVACY_ or FAKE_GENERIC_ followed by 8+ chars.

Mirrors the scanner's directory scan and version commands. Writes finding metadata to
the requested report path or stdout when the path is "-".
Reports carry only RuleID, File and StartLine, never the matched text.
"""

import json
import os
import re
import sys
from pathlib import Path

PATTERNS = (
    ("fake-leak", re.compile(rb"FAKE_LEAK_[A-Z0-9]{8,}")),
    ("fake-privacy", re.compile(rb"FAKE_PRIVACY_[A-Z0-9]{8,}")),
    ("generic-api-key", re.compile(rb"FAKE_GENERIC_[A-Z0-9]{8,}")),
)


def main(argv: list[str]) -> int:
    if argv[:1] in (["version"], ["--version"]):
        print("8.99.0-fake")
        return 0
    opts = {}
    it = iter(argv[1:])
    for a in it:
        if a in (
            "--source",
            "--exit-code",
            "--report-format",
            "--report-path",
            "--report-template",
        ):
            opts[a] = next(it)
    root = Path(opts["--source"])
    findings = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        data = p.read_bytes()
        for rule, pattern in PATTERNS:
            hit = pattern.search(data)
            if hit:
                line = data[: hit.start()].count(b"\n") + 1
                item = {"RuleID": rule, "File": str(p), "StartLine": line}
                if os.environ.get("FAKE_GITLEAKS_SPAN_NEXT_LINE"):
                    item.update(StartLine=line - 1, EndLine=line)
                if os.environ.get("FAKE_GITLEAKS_NO_LINE"):
                    del item["StartLine"]
                findings.append(item)
    if opts.get("--report-path") == "-":
        print(json.dumps(findings))
    elif opts.get("--report-path"):
        Path(opts["--report-path"]).write_text(json.dumps(findings), encoding="utf-8")
    return int(opts.get("--exit-code", "1")) if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
