# Prioritized and distributed snapshots

Use one coordinator to export selected repositories from several machines to a shared rclone
remote. Each worker scans and exports its own checkouts, then sends batches directly to the
remote. Merge publishes one dated snapshot with the same layout and manifests as a regular run.

## Pick what goes first

Start with the tools needed to restore your workspace and the services you need to bring up
first. Follow with shared libraries and clients, then documentation. Leave scratch repositories,
mirrors, and generated archives out of the include list if they can be recreated.

[Example configuration](../config/repo-snapshot.example.toml) shows this order.
`source.priority` accepts a list of names or lists of names. Each entry defines a 1-based tier.
Order within each tier follows the list. Unlisted repositories form a final alphabetical tier
with `source.unlisted = "after"`. Use `"skip"` to omit them.

`source.include` is an exact-name allowlist when nonempty. `source.exclude` accepts globs and
always wins. The existing `include_repos`, `exclude_repos`, remote owner filters, and symlink
policy still apply. Use `--repos a,b,c` and `--tier N` on `run`, `sync`, `export`, or
`distribute plan` to narrow the selection. Both filters can be used together.

## Set the concurrency and batch size

`execution.repo_parallelism` caps concurrent repo work, with `execution.max_workers` as the
fallback. `remote.batch_parallelism` caps concurrent upload batches and each repo uploads one
batch at a time. `--repo-parallelism` overrides the repo cap on `run`, `sync`, and `export`.
Use `--batch-parallelism` on `run` and `export`, or `--set remote.batch_parallelism=3` for
an override shared by all commands. Keep overrides consistent across `plan`, `run`, and `merge`.
`remote.batch_max_files` and `remote.batch_max_bytes` bound each batch. Use the existing
`batch_timeout_seconds`, `batch_adaptive`, and `batch_retries` settings to tune retry behavior.

`remote.transfers` is the transfer budget for the whole run. The uploader divides it by the
number of concurrent slots and rounds each slot down to a whole transfer. It also divides
`remote.tpslimit` among the slots. For example, six transfers and nine TPS across three slots give
each slot two transfers and three TPS. rclone enforces each rate independently, so startup bursts
can coincide. Jobs outside this coordinator's invocation use their own budgets.

## Set up the workers

1. Install the same version of `repo-snapshot`, along with Git, rclone and the configured secret
   scanner on each worker. Make `repo-snapshot` available on the noninteractive SSH `PATH`.
2. Configure noninteractive SSH from the coordinator. Each `[distribute.workers.ID]` uses an SSH
   alias or `ssh = "local"`. `max_jobs` caps concurrent shards on that destination. An empty
   `repos` list allows the worker to run any eligible checkout that it has.
3. Configure the same rclone remote name and destination on every worker. The coordinator sends
   its effective config over SSH standard input. Each host expands `~` locally and uses its own
   rclone configuration and credentials. Put the working Git checkouts in `source.projects_dir` on
   the workers that can export them. For names present on more than one worker, use the same origin.

Distribution needs a positive `remote.tpslimit` and `export.emit_json_manifest = true`. The
coordinator saves its ledger under `execution.state_dir/distribution/plan.json`. Each worker
stores its own staged files, batch journal, and receipt under `distribution/` in its configured
state directory. Keep the coordinator and worker state directories across retries. The worker
keeps an unfinished repo's staged files until its upload succeeds, then releases that space.

## Run and resume

```bash
repo-snapshot distribute status -c snapshot.toml
repo-snapshot distribute plan -c snapshot.toml --tier 1
repo-snapshot distribute run -c snapshot.toml
repo-snapshot distribute status -c snapshot.toml
repo-snapshot distribute merge -c snapshot.toml
```

`plan` discovers eligible repositories on each worker and records an ordered list of assignments.
One repo and all its batches belong to one worker. Assignments are grouped into waves, bounded by
each worker's `max_jobs` and the lowest of the repo, batch, and transfer limits. A worker can own
multiple shards if it has slots. Batch membership is recorded when the assigned worker inventories
its export, so a cold plan does not need to stage every repository upfront.

`run` advances wave by wave. If a worker fails or the SSH reply is lost, `run` exits 10, keeps
completed receipts, and stops before the next wave. Repeat `run` with the same configuration.
Successful workers return their receipt without uploading again. Failed uploads verify completed
batches against the remote and continue with the remaining batches. An active attempt holds its
shard lock so a reconnect cannot start another copy. Use `status --json` for assigned worker,
per-repo status, and completed batch records. Worker `distribute-worker` logs show batch throughput
and upload ETA as batches run. Total elapsed time depends on checkout size, scan time, and remote
throughput.

`merge` checks that every repo has a receipt and that staged remote paths match the merged
worker ledgers. It then uploads the shared manifest and moves the staging folder into place. It
updates the configured LATEST pointer and applies the existing archive and retention settings.
Repeat `merge` if publication was interrupted. Run `plan --new` after a successful merge to start
another export in the same coordinator state directory.

Use a single coordinator state directory per destination. Workers need access to the same staging
folder, so avoid launching other coordinators or snapshot jobs against the same destination during
an active distribution. Distributed runs start in a fresh folder and share no files with the
previous snapshot during upload. A regular `run` can reuse unchanged files in a prior snapshot.
