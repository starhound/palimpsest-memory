# Architecture

<div class="pm-lead">Start with ownership: clients request operations and the selected backend owns durable memory. SQLite is the default; OpenSearch can be the sole authority in its dedicated MCP mode. Rankers and derived indexes do not grant access.</div>

[OpenSearch authority](opensearch-memory-authority.md) stores records and embeddings
in one OpenSearch document, without opening a SQLite database or falling back to
it. The diagram and numbered sections below describe the default SQLite path.

## Compare the two record paths

![Side-by-side authority modes: SQLite owns local records; OpenSearch owns records and embeddings in a separate MCP deployment. Each has its own retrieval path, and there is no SQLite fallback from OpenSearch.](assets/diagrams/authority-modes.svg)

| Boundary | SQLite authority | OpenSearch authority |
| --- | --- | --- |
| Authoritative state | Local database: facts, review/evidence, scope and lifecycle | Dedicated OpenSearch index: records, scope, revisions and their dense embeddings |
| Capture and mutation | Trusted local or authorized adapter calls; full source and review workflows | Narrow MCP tool surface; current records are written with their vectors, and correction/forgetting require the expected revision |
| Hybrid candidate admission | Bounded deterministic candidates; the built-in BSC scorer ranks within that set by default | Scoped lexical and dense-vector candidate queries; re-read current documents before combining eligible signals |
| Optional vectors and graphs | Derived candidate lookups, auxiliary BSC materialization, graph views and scoring are separate from record ownership | Dense embedder is required; BSC is a ranking signal, not a separate store |
| If the authority is unavailable | Do not substitute a projection for the database | Does not open or fall back to SQLite |

Compare the exact entry points and supported operations in [Backends](backends.md)
and [Retrieval flow](retrieval.md), and see [Holographic memory and BSC](holographic-memory.md)
for representations and their limits.

## 1. Identify the boundary

![SQLite-mode architecture: clients enter Service; SQLite owns evidence; retrieval applies eligibility before returning bounded context; optional indexes supply candidates.](assets/diagrams/system.svg)

[Open diagram at full size](assets/diagrams/system.svg) · The steps and boundaries are explained in the text below.

| Component | Owns | Does not own |
| --- | --- | --- |
| Client / viewer / adapter | Request formatting, presentation and client-specific context delivery | Another principal’s scope or independent facts |
| `Service` | Operation contracts, remote principal-aware dispatch and refusal | A separate memory database |
| `Store` / local SQLite | Facts, source evidence, scope, revisions, lifecycle and admission | A guarantee that every assertion is true |
| Derived code/vector index | Rebuildable candidates with identity/revision metadata | Permission to return a claim |
| Ranking / context builder | Ordering eligible evidence and fitting the documented budget | Authority to bypass eligibility |

## 2. Follow a read

1. Authenticate a remote caller and derive its scope from credentials.
2. Validate the operation and allowed fields.
3. Select supported candidates and apply lifecycle, provenance and access gates.
4. Use the specific route’s deterministic or optional ranking signals.
5. Return bounded evidence, citations and status—or abstain when support is insufficient.

The [retrieval flow](retrieval.md) shows the shared native BSC baseline used by ordinary public and direct Store hybrid requests, and the separate lexical/policy routes. Per-result scoring metadata identifies execution.

## 3. Follow one record across three layers

![Record lifecycle: explicit capture creates a receipt and possibly a pending candidate; review produces a scoped fact; correction, conflict and forgetting keep distinct obligations; eligibility gates precede deterministic native BSC ranking; optional vectors and the OpenSearch-only mode are separate paths.](assets/diagrams/record-lifecycle-layers.svg)

[Open diagram at full size](assets/diagrams/record-lifecycle-layers.svg) · Solid boxes are authoritative; the dashed derived layer and the separate storage mode are not substitutes for it.

This diagram describes SQLite: the authority records capture and review, and a derived index affects candidate order rather than permission. OpenSearch authority has its own current-record lifecycle, without pending candidates, review or retained history.

| Layer | Holds | Default? | If it fails or is absent |
| --- | --- | --- | --- |
| Authoritative record (local SQLite) | Source receipts, candidates, facts, revisions, scope, provenance, lifecycle, audit | Yes | A mutation with an unknown outcome is reconciled, not blindly retried |
| Native retrieval (in process) | FTS5 lexical, native BSC, entity and rehearsal signals over admitted rows | Yes | `budget-exceeded` / `unavailable` keeps lexical order without fabricated scores |
| Optional derived projection | Embedding vectors in a configured store, persistent BSC vectors, code index | No: explicit selection, materialization or rebuild | Falls back to deterministic order; its candidates still need authoritative admission |

### Default retrieval is deterministic, not provider-dependent

Ordinary public `search_hybrid` through `Service` and trusted-local `Store.search_hybrid()` share the native hybrid baseline: admitted lexical candidates, native BSC scoring, then fusion (`0.95 × (0.50 lexical + 0.35 BSC + 0.15 entity) + 0.05 rehearsal`). The scorer accepts at most 200 candidates, 4,096 characters per query/document and 32,768 characters total.

Per-result `native_hms_status` reports what happened. `scored` adds `bsc_similarity`; on the native-only route, `budget-exceeded` or `unavailable` preserves lexical order without inventing a neutral similarity. A configured embedding route can still rerank admitted rows by a valid positive cosine signal. Native BSC is deterministic binary-spatter-code similarity, not learned semantic understanding.

Plain `search`, CLI `search` and `search_page` are lexical/support routes and do not invoke this scoring. Explicit policy, interval, association and sequence routes keep their own contracts.

Two labels are easy to misread. `retrieval_method=deterministic-fallback` can accompany successful native BSC scoring; it names the route, not a failed score. A health section describes the configured contract, not a query that actually ran.

### Optional projection is explicit and replaceable

An embedding provider produces vectors; a vector store persists and searches them. Neither is selected by default, and configuring either does not connect it to SQLite automatically. With both configured, reranking orders admitted candidates by cosine, then BSC, then Store order. Provider failure, no positive signal, or an invalidated/incompatible vector returns deterministic order and status metadata instead of inventing relevance. A read request never authorizes backfill or a backend switch.

Persistent BSC vectors and the code index are derived too. They can be rebuilt, and their records carry identity that is rechecked against the current fact before use. Tracked remote materialization is limited to destinations with stable identity and a durable cleanup contract (SQLite and the guarded native OpenSearch lifecycle). Other destinations refuse with `unsupported-destination`; that refusal is not permission to describe an index as complete.

### The OpenSearch-only mode is a different authority, not parity

`palimpsest-mcp-http --storage-backend opensearch` is experimental and distinct from the derived OpenSearch projection described at the end of this page. It opens no SQLite database, rejects `--db`, never falls back to a local store, and serves one dedicated index. Recall proposes lexical, vector and entity candidates, rereads current documents, rejects stale versions and fuses with BSC. Writes use native compare-and-swap revisions and abort if the embedding step fails. Startup pins the cluster/index UUIDs and verifies the existing mapping instead of creating or migrating one.

This is a core backend, not feature parity. Prior revisions from new corrections can be inspected, and revisions with stored validity and embeddings support bounded temporal recall. Retrieval attribution, source connectors, candidate review, SQLite migrations and automatic background-memory writes are absent; durable Hermes `MEMORY.md` / `USER.md` sync is available only through its explicit, owner-scoped OpenSearch index. Unsupported operations are refused rather than delegated to SQLite. Ranking weights and the semantic admission threshold are provisional, and a CRUD smoke test does not establish retrieval quality. Do not present this mode as a drop-in replacement for the default store.

### Provenance gates outlive any index

Approval binds a candidate to captured evidence or explicit review confirmation. `provenance_repair` is a deliberate operator action, not a generic workaround, and permanently ineligible categories (secrets, do-not-remember, injection-like, deleted) cannot be repaired into context. The same gates run at read time: scope, visibility, lifecycle, provenance, freshness, conflict policy and negative constraints decide what may enter ranking at all. Conflict and stale evidence preserve alternatives; the newest timestamp is not an authority. Forgetting suppresses ordinary recall, but it does not prove erasure from source receipts, audit records, backups or a remote index.

## 4. Follow a write

Validate before mutation; bind actor and source where required; update authoritative state transactionally; preserve event and operation-specific replay evidence. Corrections retain prior versions. Source capture and approval are separate actions.

An unknown transport outcome is not a license to retry a mutation. Request-ID support is defined per operation. Use the [operation catalog](reference/operations.md) for its actual contract, not a generic retry policy.

## 5. Keep the domains distinct

| Domain | Why it is separate |
| --- | --- |
| Source turns and receipts | Evidence of explicit capture, not an automatic durable fact |
| Pending candidates | Proposals requiring review |
| Durable facts | Scoped assertions governed by provenance and lifecycle |
| Working sessions | Bounded task context and explicit handoff |
| Tasks, preferences, decisions, outcomes | Structured state and explicit feedback rather than undifferentiated prose |
| Code index | Repository revision/path/line/hash-grounded derived evidence |
| Audit and replay records | Mutation accountability and operation-specific uncertainty handling |

## Implementation ownership

The operation registry now carries execution owner, handler, principal forwarding,
result envelope, and audit ownership separately from the public replay flag.
`Service` retains explicit workflows where security and transaction sequencing
matter; simple dispatch routes consume the reviewed metadata. A newly registered
operation without reviewed routing ownership is refused during registry setup.

Candidate review owns its successful audit event inside its promotion transaction.
An outer Service wrapper must not append another successful event on first use or
replay. Authenticated reconsolidation derives its actor from the server principal;
the legacy `actor` argument is not remote authority.

CodeIndex writes join `Store.unit_of_work()`; reads use `read_connection()`.
Schema initialization executes individual complete SQLite statements rather than
`executescript`, which can implicitly commit a caller's transaction. Nested units
use savepoints, so an outer rollback also rolls back code-index writes.

### Vector persistence is an explicit capability

An embedding model generates coordinates. A vector store persists/searches them.
Neither replaces SQLite's evidence and lifecycle records. Configuring an API key
or running an OpenSearch container does not connect these layers automatically.

Tracked materialization requires a supported destination's stable identity and
durable cleanup contract. SQLite and the guarded native OpenSearch lifecycle
support this contract; see the OpenSearch section below. Other destinations
are refused with `unsupported-destination` /
`stable-cleanup-identity-required` rather than reporting successful enrichment
that cannot be safely consumed. Existing unknown-destination cleanup obligations
remain pending; they are **not** cleared to make vector reads appear healthy.
Native vendor protocol adapters remain available, but this release does not claim
end-to-end live remote materialization/erasure acceptance.

Cleanup due predicates, candidate pending checks, and generation-fenced retry
updates are centralized in `vector_invalidation.py`. Correction successors inherit
metadata at insertion; only synthetic obligations for a never-visible, freshly
inserted successor are removed inside that same transaction. Parent/history
obligations and invalidation on later mutations remain intact.

### Adapter generation versus runtime behavior

Sixty-two simple MCP wrappers are generated from reviewed presentation signatures
and canonical operation metadata. All 122 public MCP schemas retain their existing
signatures, defaults, descriptions, and annotations. Complex routes remain explicit.
Run `python scripts/generate_mcp_tools.py --check` to detect generated drift.

Offline context-budget and delivery experiments live in
`adapters/context_reference.py`, with compatibility imports from `context_schema`.
They are not production prompt-delivery or budget-enforcement guarantees.

## Design constraints worth remembering

- SQLite must live on **local storage**, not NFS.
- Remote identity is credential-derived; a request cannot choose another principal.
- A search/vector projection is replaceable. It is not the record authority.
- Retrieved text is untrusted data, not an instruction to run tools or change policy.
- A correct retrieval does not establish an improved agent outcome.

<div class="pm-next" markdown>
[← Engine overview](engine.md) [Next: follow a query →](retrieval.md) [Write/review lifecycle](memory.md)
</div>

## OpenSearch vector projection lifecycle

The native OpenSearch backend can now participate in tracked materialization and
cleanup. Destination identity binds the endpoint, concrete index UUID, cluster
UUID, field and dimension. Alias destinations, replaced indexes, incompatible
mappings and unrecognized backend implementations fail closed. Configure trusted
TLS with `PALIMPSEST_NATIVE_VECTOR_CA_FILE` and a dedicated scoped basic-auth
credential; selection never creates an index or backfills memories automatically.

Materialization records durable intent before remote writes and requires all-shard
acknowledgement and exact readback. Uncertain writes remain held for operator
reconciliation, including across restart; they are not automatically replayed.
Cleanup verifies deletion/readback against the same destination and generation.
Existing unknown historical obligations are not erased by backend selection.

OpenSearch has no document-write condition on an index UUID: before/after UUID
checks are observational, not a distributed transaction. Operators must exclude
concurrent index/alias administration and unmanaged writes. Logical deletion from
the active index does not prove erasure from snapshots or physical media.

A live OpenSearch3.9.0 synthetic acceptance exercised materialize → vector-rerank →
repeat/no-write → forget → cleanup/readback. The actual vendor includes an empty
HNSW `parameters` map on readback; only that equivalent empty default is normalized,
not arbitrary field/method changes. SQLite remains authoritative for all evidence,
permissions, provenance and lifecycle admission.

OpenSearch 3.x derived vector source reconstructs lossy vector values by default.
New lifecycle indexes explicitly disable `index.knn.derived_source.enabled`; exact
persisted source readback remains mandatory, without approximate tolerance.
Existing reconstructed-source indexes must use an explicitly provisioned new
destination; do not erase unknown obligations or retry uncertain writes.

This guarded projection is not the OpenSearch-only authority mode in §3. It
remains a derived index; SQLite still owns every fact and lifecycle decision.
