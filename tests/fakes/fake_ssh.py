from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    *options, host, command = sys.argv[1:]
    if (
        options != ["-T", "-o", "BatchMode=yes", "--"]
        or command != "repo-snapshot distribute worker"
    ):
        return 2
    raw = sys.stdin.buffer.read()
    task = json.loads(raw)
    shard = task.get("shard")
    log = Path(os.environ["FAKE_SSH_LOG"])
    env = dict(os.environ)
    if homes := env.get("FAKE_SSH_HOMES"):
        env["HOME"] = str(Path(homes) / host)
        env["XDG_STATE_HOME"] = str(Path(env["HOME"]) / "state")

    def record(event: str) -> None:
        with log.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps([event, host, shard["repo"] if shard else None, time.monotonic()]) + "\n"
            )

    record("start")
    try:
        response = subprocess.run(
            [sys.executable, "-m", "repo_snapshot.cli", "distribute", "worker"],
            input=raw,
            capture_output=True,
            env=env,
            check=False,
        )
        if shard and env.get("FAKE_SSH_DROP_RECEIPT") == shard["repo"] and response.returncode == 0:
            return 255
        sys.stdout.buffer.write(response.stdout)
        sys.stderr.buffer.write(response.stderr)
        return response.returncode
    finally:
        record("finish")


if __name__ == "__main__":
    sys.exit(main())
