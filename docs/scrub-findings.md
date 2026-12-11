---
title: Snapshot secret-scan findings
category: engineering
tags: [snapshot, secret-scan]
status: active
source: Local staged and rclone verification on 2026-12-11
---

# Snapshot secret-scan findings

A run with one scrub pass left ai-harness blocked after gitleaks reported a further match in
a multi-match fixture on rescan. The revised flow makes a second line pass and can drop a
persistent file from the private staged copy when its finding has a valid location. A
clean rescan is required before packaging. A missing location or scanner error keeps the
repo out. The scanner report contains rule, path and line metadata. Fingerprints cover
the entire reported span, including continuation lines.

The finding counts below come from the real CLI, gitleaks 8.30.1, and rclone 1.75.2 with an
isolated local destination. The CLI promoted both repositories, completing 149 batches and
774,072,555 bytes with zero blocked repos. Exit 10 recorded that both source trees had local
changes. The run used the repositories' committed HEADs.

A second run with the same local destination also promoted both repos and archived one
previous snapshot. The unchanged ai-core zip retained its inode, modification time and size.

| Repository | Custom privacy findings scrubbed | Reviewed non-credentials allowed | Other credential-shaped findings scrubbed |
|---|---:|---:|---:|
| ai-core | 0 | 2 | 3 |
| ai-harness | 14,187 | 1 | 14 |

The custom rules flagged internal IDs, home paths, personal emails, infrastructure IPs and an
employer domain. These can expose private context and stayed scrubbed. The three reviewed
exceptions below were loaded into the isolated verification config. They can be added to a
production config after its owner reviews the destination and policy.

| Repository and path | Rule and fingerprint suffix | Reason |
|---|---|---|
| ai-core / tests/monitoring/test_proxy_proof.py | generic-api-key / 17d8415e0802 | Published WebSocket sample nonce |
| ai-core / tests/substrate/test_second_consumer_seam.py | generic-api-key / 34160d8ef112 | SHA-256 pinned by the API surface test |
| ai-harness / tests/test_publish_safety_corpus.py | aws-access-token / 73a55df97c1f | Sequential mock access-key ID used by the rejection test |

No active credential was confirmed. The remaining 17 findings stayed scrubbed pending owner
review. They include generic findings in tests, prose and a runtime logging call, plus five
Sourcegraph-rule hits on bare hexadecimal text in documentation. Each of those documentation
rows contained a Git commit ID and a second bare identifier. The rule also matches bare
40-character hexadecimal strings. A local scrub export regenerates the private manifest
with exact paths, lines and fingerprints.

If an owner confirms a genuine credential, remove it from the listed source path, replace it
with an environment reference, and rotate it if it was ever committed. A fleet runtime
credential belongs in the owning Doppler project and fleet runtime config. A credential
consumed exclusively by GitHub Actions belongs in an Actions environment or repository
secret with access limited to the consuming workflow. The owner should move the value
through the secret-handoff workflow.

If policy requires rewriting history after rotation, the repository owner can prepare a
restricted replacement file and run the following in an isolated clone after coordinating
with collaborators.

```bash
git filter-repo --sensitive-data-removal --replace-text /secure/owner-prepared-replacements.txt
```

A rewrite changes commit IDs and signatures and disrupts existing clones, branches and open
PRs. Copies in forks, caches and previous snapshots require separate handling.
