# How the engine works

Read these pages in order for the mental model. Start with the system boundary, then follow a read request, then examine the algorithms.

<div class="grid cards" markdown>

-   **1 · Architecture**

    Where clients enter, who owns facts, and why external indexes cannot become authorities.

    [Follow the system →](architecture.md)

-   **2 · Retrieval**

    How a query becomes eligible candidates, ranked results and a bounded context packet.

    [Follow a query →](retrieval.md)

-   **3 · Techniques**

    BSC/HDC algebra, lexical support, entity evidence, optional embeddings and actual dispatch paths.

    [Inspect the mechanisms →](engine-techniques.md)

</div>

## What stores evidence, and what only helps find it?

![Backend model: SQLite owns evidence and lifecycle; optional indexes return candidates, embedding providers produce vectors, and native OpenSearch has a guarded derived lifecycle.](assets/diagrams/backend-model.svg)

[Open backend model at full size](assets/diagrams/backend-model.svg). This static diagram needs no script renderer; the same boundaries are described below.

| Component | Responsibility | Operational consequence |
| --- | --- | --- |
| SQLite evidence store | Authoritative facts, source/review lineage, scope and lifecycle state | Keep on local storage; back up identity and required key sidecars, not just vectors |
| Native retrieval | Default hybrid lexical/BSC/entity scoring; separate plain lexical and explicit-policy routes | Works without an embedding API; inspect per-result native scoring status |
| Optional vector/index backend | Derived candidate lookup/projection | Availability or similarity does not authorize recall; SQLite eligibility still applies |
| Optional embedding provider | Converts content/query into vectors | Separate from index storage; provider/model/dimension changes need compatibility and validation checks |
| Native OpenSearch lifecycle | Optional tracked materialization and cleanup with destination identity and exact readback | Requires explicit operator setup; selection does not backfill data |

An embedding provider is not the evidence database, and a vector server is not the model producing its vectors. A configured backend name does not prove a remote service was called. Optional backend adapters and explicit projection tooling have their own [validation and lifecycle gates](backends.md); do not infer production readiness from adapter presence. The native OpenSearch lifecycle is implemented; shared authoritative storage and activation in a particular deployment are separate claims.

## Follow one claim through the engine

1. Capture creates source evidence and, for supported paths, a pending candidate.
2. Review binds an exact claim to evidence or explicit confirmation; it is not automatic truth adjudication.
3. Retrieval chooses candidates, then enforces scope, provenance and lifecycle eligibility before bounded context delivery.
4. Correction supersedes a claim while retaining lineage; conflicts and stale evidence need their own decisions.
5. A [freshness impact preview](retrieval.md#compare-impact-and-review-a-process-local-change) compares a proposed age policy without changing facts; explicit reviewed activation is local to one process.
6. Forgetting suppresses recall. Retention and external cleanup have separate preview/confirmation/receipt obligations.

Run the [disposable lifecycle lab](guides.md#disposable-capture-to-retention-lab) to observe these transitions. The [existing lifecycle diagram](memory.md) and [retrieval routing diagram](retrieval.md) remain the detailed flows.

## Compare selection before changing defaults

An administrator can [compare lexical/diversity presentation policies](retrieval.md#compare-presentation-policies-on-a-shared-query-window)
on a single authorized query window. The report gives IDs, rank changes and
selection reasons under one snapshot and shared budget. It writes no memory or
attribution and makes no correctness judgment.

## Keep three layers separate

| Layer | Answers | Must not be confused with |
| --- | --- | --- |
| Authority and lifecycle | May this principal use this evidence in this state? | A similarity score |
| Retrieval and ranking | Which eligible evidence supports this query? | An adjudication that the claim is true |
| Agent decision | Did this evidence help finish the task correctly? | A passing retrieval test |

The [memory lifecycle guide](memory.md) explains the write/review transitions. The [evidence section](evidence.md) explains what has actually been measured.

## The central distinction

**Ordinary public hybrid recall and direct Store hybrid recall share the native BSC scorer by default.** Plain lexical operations and explicit policy/interval routes remain separate. The routing diagram and executable verification on the next page show the distinction; per-result metadata records whether scoring ran.

**Next: [Architecture →](architecture.md)**
