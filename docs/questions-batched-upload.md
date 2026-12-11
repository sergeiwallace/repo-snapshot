---
title: Batched snapshot upload decisions
category: engineering
tags: [snapshot, upload]
status: proposed
source: Batched resumable upload work order
---

# Batched snapshot upload decisions

## Acceptance criteria

1. When the CLI uploads a cold or warm snapshot, it limits each copy to one repository and the configured file and byte budgets. An unsplittable file travels alone. Parallel uploads respect the configured worker limit.
2. When a copy times out, the run retries with smaller batches where possible and keeps uploading other files. Successful fast copies can increase the batch limits within their bounds.
3. When an upload is interrupted or a batch exhausts its attempts, the batch ledger and CLI status identify the outstanding work. Repeating the request verifies and skips completed batches, keeps the incomplete remote folder, and promotes only after the required files are present.
4. When a warm upload sees unchanged files, their bytes are not sent. Files removed from the local snapshot are removed from the reused folder before promotion. Archiving, latest-pointer publication, the managed marker, and retention protection still apply.
5. When configured export globs omit files, neither output format contains them and both manifests record the relevant globs and exclusion count.
6. When scrub removes a finding, a clean rescan remains required. Allowances apply only to an exact reviewed fingerprint. Scanner failures and unresolvable locations keep the affected repo out of the snapshot.

## Questions

- **What identifies the work to resume?** Options are an explicit resume flag or a repeat of the same command and repository selection. Recommend repeating the same request. The destination, source directory, mode, archive setting and requested repo set identify the checkpoint. Re-export and re-scan current commits and policy, reusing batches only when their local contents still match.
- **How should fingerprint reviews migrate?** Options are rejecting historical entries with no reviewer/date or accepting them as legacy exceptions. Recommend continuing to honor existing reason-only entries, identifying their missing metadata, and requiring reviewer and review date together when either field is set.
- **What does a multiline fingerprint cover?** Options are retaining the first-line hash or hashing the whole matched span. Recommend the span. An edit to a continuation line now invalidates the allowance. Operators should review and regenerate any multiline entries backed by a first-line hash.
- **What if one file exceeds the byte limit?** Options are changing the remote format to support multipart files or copying the file alone. Recommend copying it alone with the batch timeout and retry policy. This keeps the remote layout and existing consumers compatible.
- **How should existing incomplete folders be handled?** Options are adopting any marked folder or limiting adoption to the legacy in-place marker on a managed snapshot while resuming new folders by journal. Recommend the latter. A whole-repo-set run can adopt the legacy folder when it is newer than any complete snapshot. Other marked folders stay reserved for their original request and local state directory.
