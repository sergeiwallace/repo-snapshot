# Security policy

## Reporting a vulnerability

Please report suspected vulnerabilities privately through GitHub's "Report a vulnerability"
(private security advisory) on this repository. Do not open a public issue. Expect an
acknowledgement within a few days.

## Design properties worth checking

- Credentials live only in `rclone`'s own configuration. This tool never reads that file and
  never accepts a secret as a command-line argument or config value.
- Export reads committed Git content only (`git archive`), so untracked and ignored working-tree
  files cannot reach the drive.
- A filename guard and a `gitleaks` scan run on every staged repository before upload. Findings
  record the file path and rule id only, never the matched value.
- Logs are written with mode 0600 and pass through a redactor for secret-like environment values
  and common token shapes.
- Retention deletes only folders that match the strict snapshot name pattern, sit directly inside
  the archive folder, and contain the ownership marker.
- The streamable-HTTP MCP transport binds loopback only, validates `Origin`, and requires a bearer
  token generated per run.
