# Read and write paths

Trace a request through the service and distinguish a refused read from an uncertain write.

## Identify the boundary { #1-identify-the-boundary }

![SQLite-mode architecture: clients enter Service; SQLite owns evidence; retrieval applies eligibility before returning bounded context; optional indexes supply candidates.](assets/diagrams/system.svg)

[Open diagram at full size](assets/diagrams/system.svg) · The steps and boundaries are explained in the text below.

| Component | Owns | Does not own |
| --- | --- | --- |
| Client / viewer / adapter | Request formatting, presentation and client-specific context delivery | Another principal’s scope or independent facts |
| `Service` | Operation contracts, remote principal-aware dispatch and refusal | A separate memory database |
| `Store` / local SQLite | Facts, source evidence, scope, revisions, lifecycle and admission | A guarantee that every assertion is true |
| Derived code/vector index | Rebuildable candidates with identity/revision metadata | Permission to return a claim |
| Ranking / context builder | Ordering eligible evidence and fitting the documented budget | Authority to bypass eligibility |

## Follow a read { #2-follow-a-read }

1. Authenticate a remote caller and derive its scope from credentials.
2. Validate the operation and allowed fields.
3. Select supported candidates and apply lifecycle, provenance and access gates.
4. Use the specific route’s deterministic or optional ranking signals.
5. Return bounded evidence, citations and status—or abstain when support is insufficient.

The [retrieval flow](retrieval.md) shows the shared native BSC baseline used by ordinary public and direct Store hybrid requests, and the separate lexical/policy routes. Per-result scoring metadata identifies execution.


## Follow a write { #4-follow-a-write }

Validate before mutation; bind actor and source where required; update authoritative state transactionally; preserve event and operation-specific replay evidence. Corrections retain prior versions. Source capture and approval are separate actions.

An unknown transport outcome is not a license to retry a mutation. Request-ID support is defined per operation. Use the [operation catalog](reference/operations.md) for its actual contract, not a generic retry policy.


## Default retrieval is deterministic, not provider-dependent { #default-retrieval-is-deterministic-not-provider-dependent }

Ordinary public `search_hybrid` through `Service` and trusted-local `Store.search_hybrid()` share the native hybrid baseline: admitted lexical candidates, native BSC scoring, then fusion (`0.95 × (0.50 lexical + 0.35 BSC + 0.15 entity) + 0.05 rehearsal`). The scorer accepts at most 200 candidates, 4,096 characters per query/document and 32,768 characters total.

Per-result `native_hms_status` reports what happened. `scored` adds `bsc_similarity`; on the native-only route, `budget-exceeded` or `unavailable` preserves lexical order without inventing a neutral similarity. A configured embedding route can still rerank admitted rows by a valid positive cosine signal. Native BSC is deterministic binary-spatter-code similarity, not learned semantic understanding.

Plain `search`, CLI `search` and `search_page` are lexical/support routes and do not invoke this scoring. Explicit policy, interval, association and sequence routes keep their own contracts.

Two labels are easy to misread. `retrieval_method=deterministic-fallback` can accompany successful native BSC scoring; it names the route, not a failed score. A health section describes the configured contract, not a query that actually ran.

[← Architecture](architecture.md) · [Next: Indexes and projections →](architecture-indexes.md)
