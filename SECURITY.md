# Security policy

Palimpsest is pre-1.0. Security fixes are targeted at the latest accepted release;
older releases are not promised backports. Tests and audit receipts provide
bounded evidence, not a guarantee against every attack or data-loss scenario.

## Reporting a vulnerability

Do **not** post credentials, memory contents, exploit-bearing private data or
unredacted logs in public issues, discussions or pull requests. Use GitHub's
**Report a vulnerability** private-advisory flow if enabled for this repository.
If unavailable, contact the repository owner through an established private
channel first; do not assume a public issue is confidential. No response-time
or bounty commitment is made.

Include affected commit/version, a minimal synthetic reproducer, expected vs.
actual behavior and the scope/authorization boundary involved. Never attach a
production database, capture commitment key or an API bearer.

## Deployment boundaries

- Local CLI access is trusted local access, not a multi-user security boundary.
- Bind HTTP/MCP services to loopback unless a reviewed authenticated transport
  and firewall boundary is configured. A loopback or relay address is not proof
  of caller identity; use the server credential registry.
- Keep SQLite on local storage, not NFS. Back up and verify identity-bound restore
  and target schema admission before changing a production deployment.
- Source evidence and retrieved text are untrusted data, never executable policy.
  Explicit correction/trust/capture approval is not inferred from timestamp order.
- External indexes are derived candidates, not record authorities. Readiness is
  not complete parity, deletion/retention proof or permission to retry uncertain
  mutations. Do not expose vendor services or embed their passwords in URLs.
- Secrets, session dumps and recovery keys belong outside Git and build contexts.
  Rotate exposed credentials even if a later commit deletes them.

## Public-release status

A private repository becoming public exposes its retained history, branches,
tags, issues, PRs, logs and release assets—not only the latest source tree.
The checklist is a mandatory review gate; the presence of this file does not
mean those surfaces have passed or visibility has changed.
