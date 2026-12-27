# How the engine works

<div class="pm-lead">Use this hub to answer three questions: where evidence is authoritative, how a request selects evidence, and what a score does—and does not—mean.</div>

If you are choosing a deployment, start with [Architecture](architecture.md) and [Backends](backends.md). If you are debugging an empty answer, go to [Retrieval](retrieval.md) first; use [Techniques](engine-techniques.md) when you need the algorithm details.

<div class="grid cards" markdown>

-   **1 · Architecture**

    Where clients enter, why exactly one store owns records, and how SQLite authority differs from OpenSearch authority and from an optional projection.

    [Follow the system →](architecture.md)

-   **2 · Retrieval**

    How a query becomes eligible candidates, ranked results and a bounded context packet.

    [Follow a query →](retrieval.md)

-   **3 · Techniques**

    BSC/HDC algebra, lexical support, entity evidence, optional embeddings and actual dispatch paths.

    [Inspect the mechanisms →](engine-techniques.md) · [Understand holographic memory and BSC →](holographic-memory.md)

</div>

## What stores evidence, and what only helps find it?

| Component | Responsibility |
| --- | --- |
| SQLite authority (default) | Owns local facts, review and source evidence, revisions, scope, and lifecycle. The full local workflow uses this mode. |
| OpenSearch authority (experimental) | Owns records, scope, and revision state in a dedicated index, with each record's embedding in the same document. This MCP mode never opens SQLite or falls back to it. It is not full feature parity. |
| Embedding provider | Converts input into a dense vector for a configured model. It does not own facts or decide access. |
| Optional projection | Stores derived vectors or other candidate data. It can be rebuilt and cannot make an ineligible record eligible. |
| Binary Spatter Code (BSC) | Deterministic binary representation computed by the built-in holographic memory machinery. Its similarity is neither a learned semantic score nor proof a claim is true. |

Start with [Architecture](architecture.md) for the two data paths, or [Backends](backends.md) to choose a mode. An OpenSearch **projection** is an optional index serving a SQLite-authoritative deployment. [OpenSearch **authority**](opensearch-memory-authority.md) is a different deployment mode, not that projection with a different name.

## Follow one claim through the engine

1. **Write or review it.** The SQLite workflow can admit an explicit fact or promote a candidate through review. OpenSearch authority commits a memory and its embedding together, with revision checks on correction and forgetting.
2. **Find candidates.** A SQLite hybrid call starts from a bounded deterministic candidate set. An OpenSearch hybrid call draws from scoped lexical and vector queries. Plain search and special policy routes can select differently; hybrid does not mean every signal runs on every request.
3. **Rank candidates that qualify.** SQLite's built-in BSC and entity scores contribute to its default hybrid ranking; learned embeddings are optional there. OpenSearch authority combines lexical rank, dense similarity, BSC, and entity match after checking candidate revisions.
4. **Return bounded evidence or abstain.** Scope, current revision, and route-specific evidence checks can rule out candidates. An empty result is not permission to invent an answer or search a different authority.

For a local exercise, start with [Capture and review](memory.md). For route selection and score meanings, see [Retrieval flow](retrieval.md).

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

<div class="pm-next">Next: [Architecture](architecture.md) for the system boundary, or [Retrieval](retrieval.md) to trace a query.</div>
