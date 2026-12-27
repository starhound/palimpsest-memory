# Retrieval: from query to context

Use this reference to trace a query from admission through evidence eligibility and ranking to the context actually returned. Start with the route map; use the diagnostic path before changing policy when recall is missing.

<div class="pm-jumps" markdown>

- [Follow the actual route](#1-follow-the-actual-route)
- [Apply eligibility before ranking](retrieval-eligibility.md#2-apply-eligibility-before-ranking)
- [Choose an operation](retrieval-ranking.md#3-choose-the-operation)
- [OpenSearch authority](retrieval-routes.md#opensearch-authority)
- [Diagnose missing recall](retrieval-diagnosis.md#diagnosing-missing-recall)

</div>

## Hermes native recall (0.19.0)

After an empty search, Hermes can try one vocabulary-based alternate. Quoted and negated queries are not rewritten. This is not general semantic inference. Two-hop results require supported relationship search and both current pieces of evidence. Dated questions depend on retained revisions. Confidence and freshness are heuristics, not probabilities or deletion rules. Recalled text remains untrusted.

<div class="pm-lead">SQLite hybrid recall starts with authorized, query-supported evidence and normally ranks it with lexical, BSC and entity signals. Learned embeddings are opt-in there. OpenSearch authority is a different engine path and can discover semantic candidates directly.</div>

## Follow the actual route { #1-follow-the-actual-route }

![Retrieval routing: eligibility precedes default native BSC hybrid scoring; optional embedding reranking and explicit policy paths keep their own contracts.](assets/diagrams/retrieval.svg)

[Open diagram at full size](assets/diagrams/retrieval.svg) · This is the SQLite flow, not the [OpenSearch authority flow](retrieval-routes.md#opensearch-authority).

The HTTP entry point is `POST /v1/dispatch` with `operation` and `args`.
Canonical MCP maps `memory_search`, `memory_search_hybrid` and `memory_search_page`
to the corresponding Service operations; Hermes prefetch uses `memory_search_hybrid`
with `prefetch=true`. The same tool name on the **separate** OpenSearch authority
server has a different contract. See the [API guide](api.md) and
[operation catalog](reference/operations.md) for concrete request shapes.
The behavior and source citations below are pinned to `1466823`.

| Entry point / selection | Activation | Candidate discovery and ordering |
| --- | --- | --- |
| SQLite `search` / CLI `search` | Default when called without overrides or a saved diversity policy | FTS5, lexical support and conditional entity neighbors; no BSC or learned vectors |
| SQLite `search_page` | Explicit operation | Bounded lexical snapshot, no hybrid reranking, interval filters or optional search policies |
| SQLite Service `search_hybrid` (HTTP/canonical MCP) | Default without applicable policy overrides or configured vector pair | Store lexical/conditional entity candidates, then native BSC + BM25 + entity scoring with bounded rehearsal |
| Trusted-local `Store.search_hybrid` / CLI `search-hybrid` | Explicit CLI command or direct call | Native hybrid or a deterministic override, never configured vectors. CLI opens an existing SQLite DB read-only and honors an applicable saved Service policy; direct Store calls do not. |
| SQLite Service `search_hybrid` with configured embedding provider **and** vector store | Operator opt-in, still subject to routing | Same lexical/conditional entity admission, then cosine order, BSC tie-break; not a vector candidate search and not the default blend plus another weight |
| SQLite `search` / `search_hybrid` with an explicit policy, interval or `subject_id` | Request opt-in; saved diversity is an admin opt-in | Deterministic Store branch; no BSC or learned rerank. `as_of` alone is **not** such a bypass |
| SQLite `embedding_search` | Separate, explicit operation | Reranks admitted evidence with configured vectors, or with signed token hashing if not configured; not a default hybrid lane |
| OpenSearch authority MCP `memory_search_hybrid` | Separate authority mode | OpenSearch lexical + k-NN + conditional entity candidate union; revision readback, then weighted lexical/cosine/BSC/entity score |

Local CLI and stdio MCP rely on filesystem trust; authenticated transports
resolve the principal before querying. In [degraded read-only mode](degraded-read-only-mode.md),
`search` and native `search_hybrid` remain available on admitted stores, but
Service refuses `search_page` and `retrieval_diagnostics` at the incident fence.

Routing evidence: [Service selection and dispatch](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/service.py#L548-L566),
[hybrid dispatch](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/service.py#L774-L790),
[canonical MCP wrappers](https://github.com/starhound/palimpsest-memory/blob/1466823/adapters/palimpsest_mcp.py#L256-L362),
[CLI read-only hybrid](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/cli.py#L744-L803),
[default route tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_default_bsc_routing.py),
and [CLI acceptance](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_native_hybrid_cli.py).

### Understand the dashboard's result scope

Search shows the namespace, workspace coverage and visibility boundary reported
with that successful response. These are the authorized outer boundaries;
eligibility and source-access checks still apply to each result. An older engine
can return results without this metadata, in which case scope is **Not reported**.
A failed refresh keeps the previous query, results and scope together as stale;
an authorization refusal withdraws protected results.

Canonical HTTP callers can explicitly request this for `search_hybrid` via
`X-Palimpsest-Response-Metadata: effective-search-scope-v1`. The authenticated
scope descriptor sits beside `result`, not inside each result row. See the
[Service scope receipt](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/service.py#L390-L415)
and [HTTP scope tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_global_http.py).

Quick find also accepts task words such as **documents**, **approvals** and
**configuration**. Results retain their canonical destination names and explain
the matched task. Use arrow keys and Enter, or choose the displayed destination.

### Read the sphere without losing the selected record

The atlas starts in BSC memory space. When projected points overlap, a chooser
lists the exact rendered candidates in stable type, label and ID order. Choose
one to inspect it; Escape or Cancel keeps the current selection. The accessible
outline remains available alongside the sphere.

Map appearance offers a session-only blue/orange category palette with a matching
text legend. Changing the palette preserves geometry, selection, depth shading,
stored connections and live activity. Reset restores the default colors.

## Choose a guide

- **[Eligibility and freshness](retrieval-eligibility.md)** — Find out why a visible record may be excluded before ranking.
- **[Ranking and context budgets](retrieval-ranking.md)** — Choose an operation, add optional embeddings and verify BSC scoring.
- **[OpenSearch and other routes](retrieval-routes.md)** — Compare authority search with other retrieval surfaces.
- **[Missing recall and policy comparisons](retrieval-diagnosis.md)** — Inspect a search snapshot before comparing or rolling back presentation policies.

[Open section: Apply eligibility before ranking →](retrieval-eligibility.md#2-apply-eligibility-before-ranking){ .pm-bookmark #2-apply-eligibility-before-ranking }
[Open section: Entity matches and relationship branches →](retrieval-eligibility.md#entity-matches-and-relationship-branches){ .pm-bookmark #entity-matches-and-relationship-branches }
[Open section: Configure age thresholds safely →](retrieval-eligibility.md#configure-age-thresholds-safely){ .pm-bookmark #configure-age-thresholds-safely }
[Open section: Preview freshness rule overlap without opening SQLite →](retrieval-eligibility.md#preview-freshness-rule-overlap-without-opening-sqlite){ .pm-bookmark #preview-freshness-rule-overlap-without-opening-sqlite }
[Open section: Compare impact and review a process-local change →](retrieval-eligibility.md#compare-impact-and-review-a-process-local-change){ .pm-bookmark #compare-impact-and-review-a-process-local-change }
[Open section: Freshness CLI acceptance on hosted interpreters →](retrieval-eligibility.md#freshness-cli-acceptance-on-hosted-interpreters){ .pm-bookmark #freshness-cli-acceptance-on-hosted-interpreters }
[Open section: Choose the operation →](retrieval-ranking.md#3-choose-the-operation){ .pm-bookmark #3-choose-the-operation }
[Open section: Choose one policy, not a stack of rankers →](retrieval-ranking.md#choose-one-policy-not-a-stack-of-rankers){ .pm-bookmark #choose-one-policy-not-a-stack-of-rankers }
[Open section: Native SQLite ordering and revisions →](retrieval-ranking.md#native-sqlite-ordering-and-revisions){ .pm-bookmark #native-sqlite-ordering-and-revisions }
[Open section: Add optional embeddings deliberately →](retrieval-ranking.md#4-add-optional-embeddings-deliberately){ .pm-bookmark #4-add-optional-embeddings-deliberately }
[Open section: Build bounded context →](retrieval-ranking.md#5-build-bounded-context){ .pm-bookmark #5-build-bounded-context }
[Open section: Read the receipts, not just the result count →](retrieval-ranking.md#read-the-receipts-not-just-the-result-count){ .pm-bookmark #read-the-receipts-not-just-the-result-count }
[Open section: Verify default native BSC scoring →](retrieval-ranking.md#verify-default-native-bsc-scoring){ .pm-bookmark #verify-default-native-bsc-scoring }
[Open section: OpenSearch authority →](retrieval-routes.md#opensearch-authority){ .pm-bookmark #opensearch-authority }
[Open section: Other retrieval surfaces, not extra hybrid lanes →](retrieval-routes.md#other-retrieval-surfaces-not-extra-hybrid-lanes){ .pm-bookmark #other-retrieval-surfaces-not-extra-hybrid-lanes }
[Open section: Diagnosing missing recall →](retrieval-diagnosis.md#diagnosing-missing-recall){ .pm-bookmark #diagnosing-missing-recall }
[Open section: Inspect the returned search snapshot →](retrieval-diagnosis.md#inspect-the-returned-search-snapshot){ .pm-bookmark #inspect-the-returned-search-snapshot }
[Open section: Preview and roll back the optional result policy →](retrieval-diagnosis.md#preview-and-roll-back-the-optional-result-policy){ .pm-bookmark #preview-and-roll-back-the-optional-result-policy }
[Open section: Compare presentation policies on a shared query window →](retrieval-diagnosis.md#compare-presentation-policies-on-a-shared-query-window){ .pm-bookmark #compare-presentation-policies-on-a-shared-query-window }