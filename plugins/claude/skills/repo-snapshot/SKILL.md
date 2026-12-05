---
name: repo-snapshot
description: Refresh, inspect or check the cloud-drive snapshot of local Git repositories (sync, export, upload, archive). Use when asked to snapshot repos to the drive, check snapshot freshness, or diagnose the snapshot pipeline.
---

# repo-snapshot

Drives the `repo-snapshot` CLI. Prefer the MCP tools (`snapshot_run`, `snapshot_sync`,
`snapshot_archive`, `snapshot_status`, `snapshot_doctor`) when the server is connected;
otherwise run the CLI with `--json` and read the summary.

| Intent | Command |
|---|---|
| Full refresh | `repo-snapshot run --json` |
| Refresh without fetching | `repo-snapshot run --skip-sync --json` |
| Some repos only | `repo-snapshot run --repos name1,name2 --json` |
| Plan only, no writes | `repo-snapshot run --dry-run --json` |
| Archive and retention plan | `repo-snapshot archive --dry-run --json` |
| Last run and remote pointer | `repo-snapshot status --json` |
| Tool and remote health | `repo-snapshot doctor --json` |

Exit codes: `0` success, `10` partial success (read `repos[]` in the summary for each
affected repo), `3` run-fatal (nothing was promoted; read `fatal_error`), `78` configuration
error, `2` usage error. A partial run still published a snapshot.

Never edit snapshot folders on the drive by hand. Do not run `archive` without `--dry-run`
unless the user asked for retention to be applied.

The helper `scripts/invoke.py` forwards its arguments to the CLI unchanged.
