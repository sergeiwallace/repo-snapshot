"""Stand-in external sync command: records start/end times for the repo path it is given."""

import os
import sys
import time

log, repo = os.environ["SLOW_SYNC_LOG"], sys.argv[1]
with open(log, "a", encoding="utf-8") as fh:
    fh.write(f"start {repo} {time.monotonic()}\n")
time.sleep(float(os.environ.get("SLOW_SYNC_SECONDS", "0.4")))
with open(log, "a", encoding="utf-8") as fh:
    fh.write(f"end {repo} {time.monotonic()}\n")
