# Contributing

```bash
uv sync --all-extras
uv run pytest -q
uv run ruff check .
python scripts/oss_hygiene.py
```

- Use `uv`, not `pip`.
- Tests describe behaviour at the real entry point (the CLI, `snapshot_run`, the MCP server) with
  real temporary Git repositories and the recording fake `rclone` in `tests/fakes/`. Name them
  `test_{given}_{when}_{then}`.
- Keep the repository free of private identifiers: no tracker ids, hostnames, personal paths or
  employer references. `scripts/oss_hygiene.py` enforces this in CI.
- `src/repo_snapshot/defaults/` holds the canonical template and plugin files. After changing
  them, refresh the checked-in copies (`config/`, `plugins/`, `skills/`) with
  `repo-snapshot plugin generate --host claude --out plugins/claude` and a plain copy; a test
  fails when they drift.
- Exit codes (0, 2, 3, 10, 78) and the config schema are a public contract; changing them needs a
  version bump.
