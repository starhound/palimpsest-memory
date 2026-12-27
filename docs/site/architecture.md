# Architecture

<div class="pm-lead">One store owns each record. A search index can help find that record, but it cannot decide who may read it.</div>

Suppose you correct a backup procedure. The old wording may still match a search, but the service must check the current revision before returning it. Where that check happens depends on the storage mode.

![Side-by-side authority modes: SQLite owns local records; OpenSearch owns records and embeddings in a separate MCP deployment. Each has its own retrieval path, and there is no SQLite fallback from OpenSearch.](assets/diagrams/authority-modes.svg)

**SQLite** is the default. Capture a proposal, review it, then recall the approved fact. **OpenSearch authority** stores the record and its embedding together through a dedicated MCP server. It does not fall back to SQLite. The two modes have different tools and review workflows.

## Optional projection is explicit and replaceable

If SQLite owns the record, adding an OpenSearch index does **not** transfer ownership. The index suggests candidates. SQLite still checks the evidence and permissions. If the optional ranker fails, inspect the reported status before trusting the ordering.

[How projection works →](architecture-indexes.md#optional-projection-is-explicit-and-replaceable) · [What to do after an uncertain write](architecture-consistency.md)

## Choose a guide

- **[Storage authorities](architecture-storage-authorities.md)** — Choose the record owner before configuring a search provider.
- **[Memory lifecycle](architecture-record-lifecycle.md)** — Follow one captured turn from review to a cited fact, correction or removal.
- **[Read and write paths](architecture-request-paths.md)** — Trace a request through the service and distinguish a refused read from an uncertain write.
- **[Indexes and projections](architecture-indexes.md)** — Understand what can be rebuilt and when a vector can change ranking.
- **[Implementation internals](architecture-internals.md)** — Find the code responsible for dispatch, audit events and generated adapters.
- **[Consistency and failure guarantees](architecture-consistency.md)** — Decide when to stop, reconcile or rebuild after a remote write.

[Open section: Compare the two record paths →](architecture-storage-authorities.md#compare-the-two-record-paths){ .pm-bookmark #compare-the-two-record-paths }
[Open section: The OpenSearch-only mode is a different authority, not parity →](architecture-storage-authorities.md#the-opensearch-only-mode-is-a-different-authority-not-parity){ .pm-bookmark #the-opensearch-only-mode-is-a-different-authority-not-parity }
[Open section: Follow one record across three layers →](architecture-record-lifecycle.md#3-follow-one-record-across-three-layers){ .pm-bookmark #3-follow-one-record-across-three-layers }
[Open section: Provenance gates outlive any index →](architecture-record-lifecycle.md#provenance-gates-outlive-any-index){ .pm-bookmark #provenance-gates-outlive-any-index }
[Open section: Keep the domains distinct →](architecture-record-lifecycle.md#5-keep-the-domains-distinct){ .pm-bookmark #5-keep-the-domains-distinct }
[Open section: Identify the boundary →](architecture-request-paths.md#1-identify-the-boundary){ .pm-bookmark #1-identify-the-boundary }
[Open section: Follow a read →](architecture-request-paths.md#2-follow-a-read){ .pm-bookmark #2-follow-a-read }
[Open section: Follow a write →](architecture-request-paths.md#4-follow-a-write){ .pm-bookmark #4-follow-a-write }
[Open section: Default retrieval is deterministic, not provider-dependent →](architecture-request-paths.md#default-retrieval-is-deterministic-not-provider-dependent){ .pm-bookmark #default-retrieval-is-deterministic-not-provider-dependent }
[Open section: Vector persistence is an explicit capability →](architecture-indexes.md#vector-persistence-is-an-explicit-capability){ .pm-bookmark #vector-persistence-is-an-explicit-capability }
[Open section: Implementation ownership →](architecture-internals.md#implementation-ownership){ .pm-bookmark #implementation-ownership }
[Open section: Adapter generation versus runtime behavior →](architecture-internals.md#adapter-generation-versus-runtime-behavior){ .pm-bookmark #adapter-generation-versus-runtime-behavior }
[Open section: Design constraints worth remembering →](architecture-consistency.md#design-constraints-worth-remembering){ .pm-bookmark #design-constraints-worth-remembering }
[Open section: OpenSearch vector projection lifecycle →](architecture-consistency.md#opensearch-vector-projection-lifecycle){ .pm-bookmark #opensearch-vector-projection-lifecycle }

<div class="pm-next" markdown>
[← Engine overview](engine.md) [Next: follow a query →](retrieval.md) [Write/review lifecycle](memory.md)
</div>
