# Storage authorities

Choose the record owner before configuring a search provider.

## Compare the two record paths { #compare-the-two-record-paths }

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


## The OpenSearch-only mode is a different authority, not parity { #the-opensearch-only-mode-is-a-different-authority-not-parity }

`palimpsest-mcp-http --storage-backend opensearch` is experimental and distinct from the derived OpenSearch projection described in [Indexes and projections](architecture-indexes.md). It opens no SQLite database, rejects `--db`, never falls back to a local store, and serves one dedicated index. Recall proposes lexical, vector and entity candidates, rereads current documents, rejects stale versions and fuses with BSC. Writes use native compare-and-swap revisions and abort if the embedding step fails. Startup pins the cluster/index UUIDs and verifies the existing mapping instead of creating or migrating one.

This is a core backend, not feature parity. Prior revisions from new corrections can be inspected, and revisions with stored validity and embeddings support bounded temporal recall. Do not assume SQLite attribution, connector, review, migration or background-write contracts apply here. Check the [authority runbook](opensearch-memory-authority.md) for opt-in capabilities; durable Hermes `MEMORY.md` / `USER.md` sync is available only through its explicit, owner-scoped OpenSearch index. Unsupported operations are refused rather than delegated to SQLite. Ranking weights and the semantic admission threshold are provisional, and a CRUD smoke test does not establish retrieval quality. Do not present this mode as a drop-in replacement for the default store.

[← Architecture](architecture.md) · [Next: Memory lifecycle →](architecture-record-lifecycle.md)