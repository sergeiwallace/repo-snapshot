# repo-snapshot

Export your local Git repositories to a timestamped, browsable snapshot on a cloud drive, once a
day or on demand. Chat assistants and other tools that can read the drive but not your machine
(or that hit Git host API limits) can then read your code from the snapshot.

Each run, in parallel and per repository:

1. fetches and safely fast-forwards clean default branches (dirty, diverged or locked trees are
   never touched, only reported),
2. exports committed content with `git archive` as `zips/<repo>.zip` plus a browsable
   `repos/<repo>/` tree with identical contents and a SHA-256 for every zip,
3. checks staged content for secret-looking filenames and `gitleaks` findings before upload,
4. promotes the new snapshot, archives the previous one and applies daily/weekly/monthly
   retention.

One failing repo never stops the others. Only run-level failures (no `rclone`, expired drive
login, nothing exported) abort the run.

### How a snapshot is promoted

The first run copies batches into a marked staging folder and then moves it into place. On
later runs, the previous snapshot's manifests and zips are archived and checked by file count
and bytes. The previous folder is then marked `.sync-incomplete` and renamed to the new dated
name. The uploader removes obsolete paths and runs `rclone copy --checksum` on each batch, so
unchanged files and deterministic repo zips keep their remote copies. With `--skip-archive`,
the uploader stages a separate snapshot and leaves the previous one in place.

Configured priority repos upload first. Unlisted uploads start with smaller repos. Large repos
split by file count and bytes. A timeout can split a batch
again, and the remaining batches continue. If any batch is still outstanding, the command
exits non-zero and keeps the incomplete folder. Repeat the same command and repo selection
with the same local state directory to resume. The run re-exports and re-scans current repo
inputs, checks completed batches by
targeted remote size and count, and copies anything missing or changed.

The per-snapshot journal is under `uploads/` in the state directory. `progress.json` tracks
the most recent upload, and `repo-snapshot status` shows its completed and outstanding batches.
Per-batch log lines include counts, bytes, elapsed time, and a rolling processing rate and ETA.
The incomplete marker is cleared and the latest pointer is updated after verification.

It works with no AI client at all. The same operations are also an MCP server and a portable
skill for Claude Code, Codex and Antigravity.

## Requirements

Python 3.11+, `git`, [`rclone`](https://rclone.org) with a configured remote (credentials stay in
rclone), and [`gitleaks`](https://github.com/gitleaks/gitleaks) (required by default; set
`secret_scan.required = false` to fall back to the filename guard only). A blocked repo's error
lists each finding as `rule in file:line (line hash H)`; after reviewing it with `gitleaks --redact`, list it under
`[[secret_scan.allow_fingerprints]]` as `<repo>:<file>:<rule>:<H>` with a `reason`,
`reviewer`, and `reviewed_on` date (`YYYY-MM-DD`). H is the truncated SHA-256 of the flagged
line or multiline span. An allowance follows the match as it moves and lapses when its content changes. Legacy
reason-only entries still apply and the run reports missing review metadata. You can also skip a rule
from that repo's own `.gitleaks.toml` with a `[[secret_scan.skip_custom_rules]]` table (`repo`, `rules`, `reason`). The custom-rule skip list refuses built-in rule IDs (gitleaks 8.30.1 list), even if a repo redefines them.

## Install

```bash
uv tool install repo-snapshot            # CLI only
uv tool install 'repo-snapshot[mcp]'     # CLI plus the MCP server
```

## Quick start

```bash
mkdir -p ~/.config/repo-snapshot
cp config/repo-snapshot.template.toml ~/.config/repo-snapshot/config.toml   # then edit it
repo-snapshot doctor          # tools, config, drive reachability, free space
repo-snapshot run --dry-run   # plan only: nothing is written locally or remotely
repo-snapshot run             # the real thing
```

Other commands: `sync`, `export [--no-upload --output-dir DIR]`, `archive [--dry-run]`,
`status`, `config show [--effective]`, `logs path [--latest]`, `logs prune`. Every command
that reports results accepts `--json`.

## Prioritized and distributed exports

Use `source.priority` to set repo order and tiers, `source.include` and `source.exclude` to select
repos, and `source.unlisted` to keep or skip repos without a priority. Use `--repos a,b,c` or
`--tier N` to narrow a run further.

Set `execution.repo_parallelism` for concurrent repo work and `remote.batch_parallelism` for
concurrent uploads. The concurrent upload processes share the configured transfer and TPS budgets.
For SSH and local workers, start with the [example config](config/repo-snapshot.example.toml).

```bash
repo-snapshot distribute plan -c snapshot.toml --tier 1
repo-snapshot distribute run -c snapshot.toml
repo-snapshot distribute status -c snapshot.toml
repo-snapshot distribute merge -c snapshot.toml
```

The plan keeps each repo and its batches on one worker. Repeat `run` to resume incomplete shards.
`merge` checks the worker ledgers before publishing one snapshot and its LATEST pointer.
See the [distributed snapshots guide](docs/distributed-snapshots.md) for worker setup and recovery.

### Exit codes

| Code | Meaning |
|---:|---|
| 0 | Everything synced, exported, scanned, uploaded and promoted |
| 2 | Usage error |
| 3 | Run-fatal: missing tool, drive auth or reachability, no disk, peer run active, nothing exported, upload or promotion failure, or a secret under `on_finding = "fail_run"` |
| 10 | Partial success: at least one repo needs attention, housekeeping failed, or a distributed wave has unfinished shards |
| 78 | Configuration error (unknown key, bad value, missing or malformed file) |

A systemd unit should treat `10` as success-with-warnings (`SuccessExitStatus=0 10`).

## Configuration

Layers, lowest to highest precedence: packaged defaults, machine defaults (`[logging]` only),
`~/.config/repo-snapshot/config.toml`, `--config PATH` or `REPO_SNAPSHOT_CONFIG`,
`REPO_SNAPSHOT_SECTION__KEY` environment variables, then repeatable `--set section.key=value`.
Unknown keys are errors. See the [default config](config/repo-snapshot.template.toml) and the
[distribution example](config/repo-snapshot.example.toml) for settings.

| `[remote]` setting | Default | Purpose |
|---|---:|---|
| `batch_max_files` | 250 | Maximum files in one batch |
| `batch_max_bytes` | 268435456 | Maximum bytes in one batch. A larger individual file travels alone |
| `batch_timeout_seconds` | 300 | Deadline for one batch attempt |
| `batch_parallelism` | 1 | Maximum concurrent batches from different repos |
| `batch_adaptive` | true | Shrink after timeouts and grow after fast copies |
| `batch_min_files` / `batch_min_bytes` | 1 / 1 | Lower bounds for adaptive limits |
| `batch_retries` | 2 | Additional attempts per batch per invocation |

To skip bulky generated files, add a glob such as `docs/evidence/**/*.png` to the existing
`[export].exclude_paths` or a repo's `[export].repo_exclude_paths`. Keep your existing exclusion
globs when editing the list. Both manifests report the export globs that matched and the total
number of excluded files.

The [upload decisions](docs/questions-batched-upload.md) and [scrub findings](docs/scrub-findings.md)
record the resume and review behavior.

Repository selection is fail-closed: `exclude_repos` globs and symlinks are rejected before any
Git read, `allowed_remote_owners` and `denied_remote_patterns` filter on the origin URL, and
`include_repos` only bypasses the owner allowlist.

To keep repositories in the snapshot when their findings can be removed, run
`repo-snapshot run --set secret_scan.on_finding=scrub` or save these settings in your config.

```toml
[secret_scan]
on_finding = "scrub"
exclude_paths = ["**/private/**"]
repo_exclude_paths = { myrepo = ["tests/sensitive-fixtures/**"] }
```

Both exclusion settings are optional. They add repo-relative globs to the `[export]` exclusions
and filter both output formats before scanning. In `scrub` mode, flagged lines in the staged
copy become `[SCRUBBED by repo-snapshot: <rule>]` with line counts preserved, and files flagged
by name are omitted. A rescan can expose more findings in a file. The uploader makes a
second pass over those lines, then omits files with persistent, locatable findings and scans
again. The repo is exported with status `SCRUBBED` after a clean rescan. The manifest records
paths, rules, line numbers and line hashes. Unresolved findings still block the repo. The default
`fail_repo` policy drops a repo on its
first blocking finding, and `fail_run` aborts the snapshot.

## Logs

`run`, `sync`, `export`, `archive`, `status`, `doctor` and `mcp serve` each write a trace-level log to
`~/.logs/repo-snapshot/YYYY/MM/DD/repo-snapshot-<command>-<pid>-<UTC>.log` (mode 0600), appends to
`.runs.jsonl`, updates `latest`, and redacts environment secrets and token shapes before writing.
`repo-snapshot logs prune` applies the `[logging.retention]` budget. The last run summary is in
`~/.local/state/repo-snapshot/last-run.json`.

## MCP and client plugins

```bash
repo-snapshot mcp serve --transport stdio        # tools: snapshot_run / sync / archive / status / doctor
repo-snapshot mcp call snapshot_status           # same dispatcher, no SDK needed
repo-snapshot plugin generate --host claude --out ./plugin-claude   # or codex, agy
```

`snapshot_archive` defaults to `dry_run = true`. Over stdio, logs go to stderr so stdout carries
only protocol frames. The streamable-HTTP transport binds loopback only, validates `Origin` and
requires a per-run bearer token written to a 0600 file in the state directory. Generated plugins
contain thin manifests that launch the installed `repo-snapshot`; they ship no `bin/` directory.

## Scheduling

`repo-snapshot run` is a plain command with stable exit codes, so any scheduler works. With
systemd, a user timer with `Persistent=true` and `SuccessExitStatus=0 10` is enough.

## Development

```bash
uv sync --all-extras
uv run pytest -q
uv run ruff check .
python scripts/oss_hygiene.py        # no private ids, hosts or paths in tracked files
```

MIT licensed.
