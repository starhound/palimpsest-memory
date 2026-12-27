# Memory lifecycle

Follow one captured turn from review to a cited fact, correction or removal.

## From capture to a corrected answer

1. Capture `Cedar | step:0 | Verify backup`. [Check the candidate](first-memory.md) before approval. A receipt alone does not answer the question.
2. Approve the intended statement. Compare the returned fact ID with the citation from a fresh read.
3. For a task that depends on this step, [bind a working set](cognition.md) with the approved revision. Ordinary recall does not require a binding.
4. Suppose the instruction changes to “Test the restore.” [Correct the source fact](memory.md#correction-and-stale-evidence), check the new citation and review the new revision before binding it. An old reference is not approval for the replacement.
5. Forget the source and check that ordinary recall no longer returns it. Handle sidecars, projections and backups separately. [Run the disposable lifecycle lab](guides.md#disposable-capture-to-retention-lab) for the source-side checks.

## Follow one record across three layers { #3-follow-one-record-across-three-layers }

![Record lifecycle: explicit capture creates a receipt and possibly a pending candidate; review produces a scoped fact; correction, conflict and forgetting keep distinct obligations; eligibility gates precede deterministic native BSC ranking; optional vectors and the OpenSearch-only mode are separate paths.](assets/diagrams/record-lifecycle-layers.svg)

[Open diagram at full size](assets/diagrams/record-lifecycle-layers.svg) · Solid boxes are authoritative; the dashed derived layer and the separate storage mode are not substitutes for it.

This diagram describes SQLite: the authority records capture and review, and a derived index affects candidate order rather than permission. OpenSearch authority has its own current-record lifecycle, without the same review pipeline or history guarantees.

| Layer | Holds | Default? | If it fails or is absent |
| --- | --- | --- | --- |
| Authoritative record (local SQLite) | Source receipts, candidates, facts, revisions, scope, provenance, lifecycle, audit | Yes | A mutation with an unknown outcome is reconciled, not blindly retried |
| Native retrieval (in process) | FTS5 lexical, native BSC, entity and rehearsal signals over admitted rows | Yes | `budget-exceeded` / `unavailable` keeps lexical order without fabricated scores |
| Optional derived projection | Embedding vectors in a configured store, persistent BSC vectors, code index | No: explicit selection, materialization or rebuild | Falls back to deterministic order; its candidates still need authoritative admission |


## Provenance gates outlive any index { #provenance-gates-outlive-any-index }

Approval binds a candidate to captured evidence or explicit review confirmation. `provenance_repair` is a deliberate operator action, not a generic workaround, and permanently ineligible categories (secrets, do-not-remember, injection-like, deleted) cannot be repaired into context. The same gates run at read time: scope, visibility, lifecycle, provenance, freshness, conflict policy and negative constraints decide what may enter ranking at all. Conflict and stale evidence preserve alternatives; the newest timestamp is not an authority. Forgetting suppresses ordinary recall, but it does not prove erasure from source receipts, audit records, backups or a remote index.


## Keep the domains distinct { #5-keep-the-domains-distinct }

| Domain | Why it is separate |
| --- | --- |
| Source turns and receipts | Evidence of explicit capture, not an automatic durable fact |
| Pending candidates | Proposals requiring review |
| Durable facts | Scoped assertions governed by provenance and lifecycle |
| Working sessions | Bounded task context and explicit handoff |
| Tasks, preferences, decisions, outcomes | Structured state and explicit feedback rather than undifferentiated prose |
| Code index | Repository revision/path/line/hash-grounded derived evidence |
| Audit and replay records | Mutation accountability and operation-specific uncertainty handling |

[← Architecture](architecture.md) · [Next: Read and write paths →](architecture-request-paths.md)
