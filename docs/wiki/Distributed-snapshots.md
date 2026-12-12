# Distributed snapshots

Wiki draft for review.

Use distributed snapshots when repositories live on different machines or a single machine is
slow to export and scan them. Install the same `repo-snapshot` version on each worker and configure
noninteractive SSH and access to the same rclone destination.

Copy `config/repo-snapshot.example.toml` and choose the repositories you need first. List them in
`source.priority`, then set `source.include` and `source.exclude` to keep the snapshot focused.
Set `execution.repo_parallelism`, `remote.batch_parallelism`, and `remote.transfers` to control
parallel work. `remote.tpslimit` is shared across the running jobs.

```bash
repo-snapshot distribute plan -c snapshot.toml --repos app-api,workspace-tools
repo-snapshot distribute run -c snapshot.toml
repo-snapshot distribute status -c snapshot.toml
repo-snapshot distribute merge -c snapshot.toml
```

The plan assigns each repo and its batches to a single worker. Repeat `run` after a failure to
resume from the batch journal. `merge` checks the worker receipts and publishes one snapshot with
its manifest and LATEST pointer. Repeat `merge` if publication was interrupted.

See the [configuration and recovery guide](../distributed-snapshots.md) for limits, worker setup,
and ledger locations.
