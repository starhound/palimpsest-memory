# Consent, invalidation and forget

## Local trust and consent

The sidecar directory must be owner-only (`0700`), with database `0600`, under a trusted parent. The database is not encrypted. Bindings include backend and credential identity. Every evidence response rechecks the working set after preparation, but these checks are not a distributed lock against later changes. Never reuse old output as current authorization.

Binding selected records is an explicit consent to keep local derivatives for those exact references; it is not source capture, remote synchronization or a consent change at the authority. Token indexing, feedback and transition observations are separate confirmed actions. Proposal approval remains separate from cognition access.

## Invalidation behavior

`episodes.recall`, `episodes.separate`, `practice.assess` and `token.search` use only remaining readable, exactly pinned revisions. If eligibility changes during preparation, they recompute once and check again. A blocked member suppresses its entire episode and project, even beyond the displayed event limit. Limits count deliverable units or hits. Optional `candidates` on `token.search` narrows search but never grants access. Responses do not expose hidden entries, reasons, candidate counts or timings. Unstable reads and authority failures return `{"status":"unavailable"}`, not empty success. Other evidence operations require the whole set.

After an authenticated snapshot establishes deletion, lost access or changed revision, local token metadata, wordpieces and vectors for the affected source are removed. Cleanup may occur even on a read or refused whole-set operation and takes effect only on commit; rollback restores rows, not permission to use them. There is no watcher between calls. Bindings and other derivatives remain until `forget`; rebind explicitly to index edited text.

For OpenSearch, an inspected revision change can invalidate local cache. The MCP server can instead give a generic refusal for forgotten or expired data; that is not proof of deletion, and cached bytes can remain. Transport or authentication failures also cannot establish a complete snapshot. Cognition does not issue remote cleanup commands or locate other sidecars.

## Forget and disposal

Run `forget` (**write**, `{}`) with confirmation to erase the entire local set, including timeline audit, votes, vectors and observations. It does not delete authoritative records. Include all affected sidecars in source deletion and credential-rotation procedures. If credentials are lost or authority is unreachable, the filesystem owner must separately retire the closed directory and backups. SQLite row deletion does not guarantee physical erasure.

For experimental discovery, omitting its flags stops using it. A clean reset uses `forget`, which discards the whole working set—not only discovery data. Credential rotation changes the binding: preserve the native principal, use a fresh sidecar for the replacement credential, and do not try to rotate a revoked credential. After emergency revocation, quarantine the old directory and follow local secure-disposal policy rather than restoring credentials to read it.

See [operation catalog](cognition-reference.md#operation-catalog) and [operator checks](cognition-operations.md).