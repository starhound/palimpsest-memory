# Indexes and projections

Understand what can be rebuilt and when a vector can change ranking.

## Optional projection is explicit and replaceable { #optional-projection-is-explicit-and-replaceable }

An embedding provider produces vectors; a vector store persists and searches them. Neither is selected by default, and configuring either does not connect it to SQLite automatically. With both configured, reranking orders admitted candidates by cosine, then BSC, then Store order. Provider failure, no positive signal, or an invalidated/incompatible vector returns deterministic order and status metadata instead of inventing relevance. A read request never authorizes backfill or a backend switch.

Persistent BSC vectors and the code index are derived too. They can be rebuilt, and their records carry identity that is rechecked against the current fact before use. Tracked remote materialization is limited to destinations with stable identity and a durable cleanup contract (SQLite and the guarded native OpenSearch lifecycle). Other destinations refuse with `unsupported-destination`; that refusal is not permission to describe an index as complete.


## Vector persistence is an explicit capability { #vector-persistence-is-an-explicit-capability }

An embedding model generates coordinates. A vector store persists/searches them.
In SQLite mode neither replaces SQLite's evidence and lifecycle records. Configuring an API key
or running an OpenSearch container does not connect these layers automatically.

Tracked materialization requires a supported destination's stable identity and
durable cleanup contract. SQLite and the guarded native OpenSearch lifecycle
support this contract; see [OpenSearch cleanup](architecture-consistency.md#opensearch-vector-projection-lifecycle). Other destinations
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

[← Architecture](architecture.md) · [Next: Implementation internals →](architecture-internals.md)