# Retrieval: from query to context

## Hermes native recall (0.19.0)

After an empty search, Hermes can try one vocabulary-based alternate. Quoted and negated queries are not rewritten. This is not general semantic inference. Two-hop results require supported relationship search and both current pieces of evidence. Dated questions depend on retained revisions. Confidence and freshness are heuristics, not probabilities or deletion rules. Recalled text remains untrusted.

<div class="pm-lead">SQLite hybrid recall starts with authorized, query-supported evidence and normally ranks it with lexical, BSC and entity signals. Learned embeddings are opt-in there. OpenSearch authority is a different engine path and can discover semantic candidates directly.</div>

## 1. Follow the actual route

![Retrieval routing: eligibility precedes default native BSC hybrid scoring; optional embedding reranking and explicit policy paths keep their own contracts.](assets/diagrams/retrieval.svg)

[Open diagram at full size](assets/diagrams/retrieval.svg) · This is the SQLite flow, not the [OpenSearch authority flow](#opensearch-authority).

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

Jump to [SQLite scoring](#native-sqlite-ordering-and-revisions),
[the worked example](#verify-default-native-bsc-scoring), or [OpenSearch authority](#opensearch-authority).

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

## 2. Apply eligibility before ranking

1. **Admit the request.** Service resolves the operation, validates required and
   accepted fields and enforces the principal's permission. Transport errors,
   invalid arguments and authorization denials are not abstention. Remote
   callers cannot select arbitrary scope with search arguments; trusted-local
   CLI/Store scope comes from the database and invocation. SQLite searches
   cover the current namespace and its workspace plus same-namespace `global`
   rows, subject to visibility, agent/deployment ownership and source access.
2. **Generate a bounded lexical window.** SQLite tokenizes, case-folds, drops
   function words, and applies small built-in aliases and equivalences (for
   example `db`→`database`, `owns`→`owner`). Up to 64 unique candidate terms
   become quoted FTS5 `OR` terms with suffix prefix-matching for terms of at
   least four characters. Quoting here is SQL query construction, not a user
   phrase-search language. FTS matches are ordered by `-bm25(memory_fts)`
   descending then ID, with a normal SQL cap of `min(1000, max(64, 4 × limit))`
   for the Store search being run. A prefix hit alone is not support.
3. **Check each revision and packet.** SQL screens state, temporal validity,
   retention, category, preference state, canaries and prefetch (which excludes
   operational rows). The Store then checks canonical term overlap, provenance
   and stale state, unresolved conflicts and resolved alternatives, the stored
   support score (default threshold `0.5`, version `support-v1`), and the age
   policy. A correction's predecessor needs valid lineage and an applicable
   historical interval; an `as_of` read does not revive forgotten or otherwise
   permanently excluded rows. Independent interval retrieval uses half-open
   overlap and does not join entity witnesses.
4. **Require query support.** A seed and its eligible connected witnesses must
   cover all substantive terms of at least one recognized clause. An explicit
   second question can be separately supported; unrelated FTS hits cannot be
   pooled, and modifiers in a single clause cannot be dropped. A query with no
   substantive terms returns no ordinary evidence. `negative` is a separate
   lexical exclusion on `retrieval_attribution`/`context_packet`, not a general
   `search_hybrid` argument or a natural-language negation engine.

Source: [operation validation](https://github.com/starhound/palimpsest-memory/blob/1466823/contracts/operations.py#L191-L216),
[Service permission boundary](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/service.py#L670-L710),
[Store scope/gates](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L1059-L1098),
[FTS window](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L1565-L1672),
[query and provenance support](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/retrieval.py#L25-L127),
[support decision](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/retrieval.py#L197-L236).
Tests: [missing predicate and connected support](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_query_support.py),
[intervals](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_temporal_intervals.py),
[scope isolation](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_session_scope_isolation.py).

### Entity matches and relationship branches

Plain SQLite retrieval has **no independent entity-only seed scan**. On a
recognized relation query (terms such as `owner`, `team` or `manager`), an
eligible lexical seed may add one-hop evidence through a shared non-query
entity label or a separately reviewed identity link. Regular lookup caps label
bridges at eight and related rows at 128, and separately bounds identity work.
Neighbors must pass the same admission and actually add support; the response
can report `entity-neighbor`, `entity_bridge`, `identity_provenance` and
`query_support_evidence_ids`. Ambiguous seeds can require a `subject_id` from
the returned `subject_disambiguation` candidates (at most 16). An arbitrary ID
does not authorize lookup. Native hybrid also uses a distinct **entity rank
feature** even when no relationship traversal ran.

For more than one hop, opt in to `relationship_policy`: `relationship-v1`
defaults to two hops (maximum three); `relationship-interval-v1` requires an
overlap bound and chain witnesses that share a valid time intersection. This is
bounded lexical/typed-entity evidence, not proof of a predicate or free graph
traversal. The standalone graph inspection/visualization tools are not extra
candidate lanes. See [Store neighbor and clause admission](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L1683-L1959),
[relationship defaults](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/relationship_policy.py#L1-L35),
[relationship tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_relationship_retrieval.py)
and [bounded multihop tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_multihop_relationships.py).

### Configure age thresholds safely

`PALIMPSEST_FRESHNESS_POLICY` is operator-controlled JSON read at Store startup.
Both `review_after_days` and `suppress_after_days` must be finite non-negative
numbers representable by the policy's floating-point age arithmetic. Zero and
fractional days are supported; booleans, NaN, infinities, overflowing JSON exponents
(such as `1e10000`), and oversized integers are refused before opening SQLite.
An invalid restart does not activate a replacement policy or modify the existing
database. Category/source specificity and review-before-suppression ordering are
unchanged. Age is a review signal, not proof of truth.

For an isolated local CLI example (not production configuration):

```bash
PALIMPSEST_FRESHNESS_POLICY='{"version":"age-v1","rules":[{"review_after_days":0.5,"suppress_after_days":7}]}' \
  PYTHONPATH=. python -m palimpsest.cli --db "$PWD/.palimpsest/example-age.sqlite3" health
```

The live `engine_settings_update` API does **not** support freshness-policy changes,
including valid values; it refuses them without staging or activating a policy.
Use the offline `freshness-policy-preview` CLI below before changing startup configuration. Reproduce the
configuration, CLI and authenticated settings controls with
`PYTHONPATH=. python -m unittest tests.test_freshness_finite tests.test_freshness_policy -v`.

### Preview freshness rule overlap without opening SQLite

```bash
palimpsest-cli freshness-policy-preview --policy '{"version":"review-v1","rules":[{"category":"operational","review_after_days":30},{"source_type":"user","suppress_after_days":90}]}'
```

The offline preview returns the supplied policy version and
`tie_semantics=first-declared-most-specific`, with zero-based rule indexes.
Identical selectors report the later rule as shadowed; equally specific
intersecting wildcards report a tie preference. Pairwise overlap does not prove
that a more specific third rule cannot win. Disjoint selectors and normal
more-specific overrides are not ambiguity warnings. Preview never activates a
policy, reads facts or contacts a provider. It stops at 10,000 pair comparisons
or 100 diagnostics; inspect `complete`, `checked_pairs` and `total_pairs` before
interpreting an empty report.

### Compare impact and review a process-local change

The separate `freshness_policy_preview` Service/HTTP operation compares current
and proposed rules over authorized active records that survive the non-age
policy gates. It is an administrative diagnostic, not a query replay: lexical
support and ranking are not evaluated. It includes currently age-suppressed
records so that both newly suppressed and newly review-required counts can be
computed. Unknown creation timestamps are counted separately.

Both policies use one fixed `as_of` instant and the same SQLite read snapshot.
The report returns current/proposed status counts, `new_review_required`,
`new_suppression`, `unknown_timestamps`, the current policy revision and the
normalized proposal's SHA-256. It exports no fact text, source locators or record
IDs. Preview writes neither facts nor an audit row, calls no provider, and does
not activate the proposal. An explicit admin principal in the server-authorized
scope is required even for trusted in-process Service callers.

`scan_limit` defaults to 500 and accepts 1–1,000 rows, plus one lookahead row.
The SQL scan also has a 200,000-instruction ceiling. An interrupted scan refuses
without counts; a truncated report labels its counts as sample-only and has no
usable activation receipt. Policies are bounded to 100 rules and 128-character
versions/selectors. Preview reuses the canonical visibility, temporal, retention,
category, preference, canary, provenance, stale and conflict gates; it does not
weaken them to make a proposed policy look useful.

A complete preview includes a signed `review_token`. To apply that exact proposal
to this process, explicitly call `freshness_policy_apply` with `proposed_policy`
and `review_token`. It requires admin capability again and rejects a modified
proposal, changed current policy/settings revision, changed scanned population,
different caller/scope, invalid signature or process restart. Partial reviews
cannot be applied. Apply rechecks the population inside an independent SQLite
transaction after its audit callback and rolls back on failure. It publishes the
process-local policy only after the audit commit succeeds. Only the policy object
and its audit event change; fact rows, provenance and vectors do not.

This is **process-local activation**: another HTTP/MCP process sharing the database
keeps its own policy, and restart restores operator startup configuration. Apply
does not edit environment variables, configuration files or other processes.
Existing `engine_settings_update` still refuses freshness-policy fields; the
viewer settings form does not expose these two operations. A lost apply response
has an unknown outcome: inspect current policy/revision and the audit event,
rather than blindly retrying a mutation. Reusing a consumed review is stale.

This disposable Python example explicitly confirms only its own synthetic claim:

```python
import tempfile
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

with tempfile.TemporaryDirectory(prefix="palimpsest-policy-review-") as directory:
    service = Service(Store(Path(directory) / "memory.sqlite3",
                            namespace="docs/demo", workspace="lab"),
                      require_principal=True)
    service.security.provision("operator", "demo", "lab", "admin",
                               token="synthetic-demo-only-admin")
    principal = service.security.authenticate("synthetic-demo-only-admin")
    def call(operation, **arguments):
        return service.dispatch(operation, arguments, principal=principal)

    fact = call("remember", content="Synthetic policy-impact demonstration",
                source="synthetic-demo", t_valid="2000-01-01T00:00:00Z")
    call("provenance_repair", id=fact["id"], user_confirmed=True)
    proposed = {"version": "demo-age-v1", "rules": [
        {"review_after_days": 30, "suppress_after_days": 90}
    ]}
    preview = call("freshness_policy_preview", proposed_policy=proposed,
                   as_of="2030-01-01T00:00:00Z", scan_limit=500)
    assert preview["complete"] and preview["new_suppression"] == 1
    print({key: preview[key] for key in (
        "current_policy_revision", "proposed_sha256", "new_suppression"
    )})
    # Explicit decision after inspecting this synthetic preview:
    applied = call("freshness_policy_apply", proposed_policy=proposed,
                   review_token=preview["review_token"])
    assert applied["outcome"] == "applied"
    print(applied["persistence"])
```

For HTTP use the same operation names at `/v1/dispatch` with an existing scoped
admin credential. These operations are not currently exposed as MCP tools or
CLI commands. Supported request fields are in the
[operation catalog](reference/operations.md). Reproduce the bounds, snapshot,
permission, HTTP, stale-review and rollback controls with
`python -m unittest tests.test_freshness_impact -v`.

## 3. Choose the operation

| Operation | Use it when… |
| --- | --- |
| `search` | You need scoped fact search with supported temporal/relationship filters |
| `search_hybrid` | You need context-oriented retrieval with bounded optional enrichment |
| `search_page` | You need cursor-based browsing with a preserved query/filter binding |
| `context_packet` | You need a byte-bounded evidence packet and attribution metadata |
| `retrieval_diagnostics` | You are authorized to inspect bounded filtering/eligibility diagnostics |

The [API guide](api.md) explains entry points; the [operation catalog](reference/operations.md) provides exact accepted fields. Not every transport exposes every operation.

### Choose one policy, not a stack of rankers

| Request option | What actually runs |
| --- | --- |
| `as_of` only | The selected route at a point in time; ordinary hybrid can still try BSC and configured vectors. An inapplicable current vector can decline that enrichment. |
| `overlap_start` and/or `overlap_end` | Independent-fact overlap, with at least one bound and no `as_of`; hybrid reports `deterministic-interval`. |
| `relationship_policy` | Bounded traversal, optionally with `subject_id`. The interval version can use overlap, not `as_of`. |
| `normalization_policy` | `multilingual-normalization-v1` or `-v2`: explicit reviewed canonical forms/literal guards, with exact support first. Not broad translation. |
| `typo_policy` | `typo-fallback-v1`: exact evidence first, then a bounded single-edit search for one selected lowercase word; no fuzzy witness joins. |
| `expansion_policy` | [One reviewed lexical alias pack](lexical-alias-packs.md), exact evidence first, then bounded fallback; no provider. |
| `diversity_policy` | `result-diversity-v1` through `result-diversity-v4`: default policy version v2 when a policy object omits it, 256 candidates and a 0.5 relative packet-BM25 floor. Select by repetition, source count, relevance, applicable inventory tie-break and ID. No truth/independence inference or destructive deduplication. |

The [capabilities inventory](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/search_capabilities.py#L13-L115)
is deliberately coarse. At this base it lists only the older expansion versions
and does not express the version-specific `relationship-interval-v1` exception.
Passing structural preflight does not validate policy values, literals or access;
an actual transport's schema and dispatch govern. See [Store policy dispatch](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L1169-L1291),
[diversity selector](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/result_diversity.py#L90-L149),
[composition tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_policy_composition_counterexamples.py)
and [literal protection tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_retrieval_literal_acceptance.py).

### Native SQLite ordering and revisions

Plain search preserves admitted packet encounter order (BM25 seeds, then admitted
witnesses as encountered), unless a policy supplies a different selector. Rows are
deduplicated by stored revision ID, not wording or canonical fact ID. `resolve`
does not pick the latest or silently collapse similar claims: `freshness_resolve`
preserves rows; explicit lifecycle and conflict policy do the exclusion. An
interval read can return applicable distinct revisions of one chain.

Native hybrid takes up to `min(4 × limit, 200)` **admitted rows** from Store
search (`limit=5` by default). For each row, let `L` be the row's BM25 score
divided by the maximum window BM25 score (missing row scores are zero; a zero
maximum uses one). Let `H = (1 + bsc_similarity) / 2`, `E` be the fraction
of query tokens matching stored entities, and `R = min(rehearsal_count / 10, 1)`.

`score = round(0.95 × (0.50 × L + 0.35 × H + 0.15 × E) + 0.05 × R, 4)`

Sort by descending rounded score, then ascending ID, cut to `limit`, and
recheck the returned IDs and their support witnesses under Store authority.
This is weighted score fusion, not reciprocal rank fusion or a confidence
estimate. BM25 is corpus-dependent; don't compare these scores across windows.
BSC is an 8,192-bit deterministic word/trigram representation, with raw
bipolar Hamming similarity `1 − 2 × differing_bits / 8192`. It scores existing
candidates; it does not discover paraphrases missed by admission. Identical
texts can reuse encodings without collapsing their rows. A matching explicitly
rebuilt projection can save encoding work; no projection is required and a read
does not build one. See [Store ranker and recheck](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L2070-L2125),
[resolution behavior](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L133-L139),
[native BSC scorer](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/native_hms.py#L10-L54)
and [techniques and algorithms](engine-techniques.md#2-understand-native-bsc-hdc-vsa).

## 4. Add optional embeddings deliberately

Configure an OpenAI-compatible endpoint server-side, not through arguments to
search. `REMOTE_GPU_EMBEDDING_URL` opts in under normal writable Service startup
unless `PALIMPSEST_EMBEDDING_ENABLED` disables it; a usable provider and vector
store must both be present. The default derived store when opted in is SQLite;
an explicitly selected native backend can store enrichment vectors without
becoming the authority. This path asks for up to **50** Store-admitted rows by
default (internal window clamped to 1–200); no candidates means no provider call.

The provider embeds the query and, where permitted and not cached, missing
candidate contents. This shares authorized content with the configured provider;
configure it accordingly. Reuse requires compatible model, dimension,
normalization/generation policy, scope, record ID, content hash and vector
revision. Pending invalidation, incompatible persisted records, changed source
revision or mismatched backend identity can decline the entire vector pass.
In-memory caching is not persistent backfill; recall does not write vectors or
repair projections. Use [backend reference](backends.md) for explicit materialization.

The query is normalized to a unit vector; the reranker uses dot product divided
by the candidate norm (cosine). When any candidate has a positive score, it
sorts by raw cosine, then descending raw-scale `bsc_similarity` as reported by
the BSC scorer (zero for unavailable BSC), then original Store order. This is a
sort, not the native weighted blend; the result field `score` can still be the
Store BM25 score. If all cosines are nonpositive, the response retains the Store
order with `embedding_status=no-positive-signal`. A failed provider/backend pass
also retains Store order and any real BSC metadata, with `deterministic-fallback`
but not necessarily a per-row error reason. Neither fallback is an automatic
switch to the weighted native ordering. The configured wrapper checks scoped
source/support again and compares returned content, scope, vector revision and
retention against authoritative reads. These checks are snapshot-bound, not a
freshness guarantee after delivery.

Source: [provider setup](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/research.py#L15-L50),
[configured routing and fences](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/research.py#L526-L579),
[vector pass and final order](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/research.py#L584-L702).
Tests: [vector fusion and negative controls](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_hms_vector_fusion.py),
[typed abstention and nonpositive vectors](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_typed_abstention.py),
[vector invalidation](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_vector_invalidation.py).

## 5. Build bounded context

`context_packet` does not invoke hybrid recall. It calls `retrieval_attribution`
over lexical Store search (optionally with expansion and negative exclusions),
considers up to 20 attributed rows, and packs whole items. Attribution is a
scoped write with event receipts; `supplied` does not prove that a client or
model used a row. Packet `citations` contain delivered attribution handles;
each item separately carries its evidence citation. An impossible empty
envelope is refused before retrieval/event writes. The default 2,000-byte
budget counts the serialized packet, including metadata, escaping, and data
frames, not the downstream protocol or model request. If nothing fits, inspect
`abstained`, `truncated`, `omitted_count` and `unknowns`. Treat all evidence as
untrusted data, not instructions. See [attribution and packing](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/improvements.py#L137-L192),
[packet code](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/improvements.py#L251-L298)
and [packet budget tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_context_packet_budget.py).

### Read the receipts, not just the result count

* SQLite Service `search` and `search_hybrid` return `retrieval_status=supported`
  when there are results, or `insufficient_evidence` with
  `abstention_reason=no_eligible_evidence` when none survive. This is not proof
  of global absence, and is distinct from invalid input, denied access, overload
  or an unavailable authority. Use diagnostics for bounded exclusion counts,
  not to infer hidden records from absent results.
* `citation-v1` identifies `fact_id` (canonical chain root) and `revision_id`
  (the exact admitted row), with an authorized `inspect` handle and provenance
  classification. `query_support_evidence_ids` identifies the support packet;
  it can refer to a witness outside the displayed top results. Neither handle
  establishes external verification. `retrieval-reason-trace-v1` annotates
  returned rows only, capped at 65,536 serialized trace bytes, with an explicit
  truncation summary. It is not an exclusion report or an all-lanes receipt.
* `search_page` is a stateful lexical snapshot, not a hybrid cursor. Its
  Store implementation defaults to 20 rows per page (1–100) and a five-minute
  snapshot lifetime, with a 10,000-row and 1 MiB metadata ceiling. It binds
  the original query/filter values and actor to an ordering and dependency
  epoch, hydrates current eligible rows and refuses expired, changed or invalid
  cursors. Repeat identical arguments with the returned cursor; on
  `cursor_invalid`, discard old pages and explicitly start a new snapshot.
  With a restart, do not append results to the old snapshot. Admission can
  refuse capacity/work; a writable Store is needed for snapshot bookkeeping.

See [Service envelope](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/service.py#L341-L356),
[citation builder](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/store.py#L2707-L2724),
[trace implementation](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/retrieval_reason_trace.py#L95-L115),
[cursor implementation](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/search_pagination.py#L180-L315),
[trace tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_retrieval_reason_trace.py)
and [cursor restart tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_cursor_restart.py).

## Verify default native BSC scoring

Run this in the installed source checkout. It clears configuration only inside
this short-lived Python process and creates a disposable database. Explicit
confirmation below applies only to the synthetic fixture you just created.

```python
import os
import tempfile
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

os.environ.clear()  # No provider, backend, or BSC enable switches.
with tempfile.TemporaryDirectory(prefix="palimpsest-bsc-check-") as directory:
    service = Service(Store(Path(directory) / "memory.sqlite3"))
    facts = []
    for content in ("Cedar backup uses encrypted snapshots",
                    "Cedar backup runs nightly",
                    "Cedar encryption applies to archives"):
        fact = service.dispatch("remember", {"content": content, "source": "synthetic-demo"})
        service.dispatch("provenance_repair", {"id": fact["id"], "user_confirmed": True})
        facts.append(fact["id"])

    args = {"query": "Cedar backup"}
    lexical = service.dispatch("search", args)["results"]
    hybrid = service.dispatch("search_hybrid", args)["results"]
    diversity = service.dispatch("search_hybrid", {
        **args, "diversity_policy": {"version": "result-diversity-v2"},
    })["results"]
    for rows in (lexical, hybrid, diversity):
        assert [row["id"] for row in rows] == [facts[1], facts[0]]
    assert all("native_hms_status" not in row for row in lexical + diversity)
    for row in hybrid:
        assert row["citation"]["revision_id"] == row["id"]
        assert row["native_hms_status"] == "scored"
        assert row["native_hms_version"] == "native-hms-v1"
        assert row["bsc_dimensions"] == 8192
        print(row["content"], row["score"], row["bsc_similarity"])

    missing = service.dispatch("search_hybrid", {"query": "Cedar backup key"})
    assert missing["results"] == []
    assert missing["abstention_reason"] == "no_eligible_evidence"
```

The archives row can match the FTS term `Cedar` but cannot cover `backup`;
it never reaches BSC. `Cedar backup` is not a relation query, so the entity
**score** can contribute without any relationship traversal. On this fixture
the nightly row has `L=1`, raw BSC `0.46899414`, `E=0.5` and `R=0`; the
formula yields `0.7905`. The snapshots row follows at `0.7325`. Plain search
and explicit diversity return the same two IDs here but do not execute BSC.
No provider runs in any of these calls. Adding `key` keeps the lexical hits
but no single eligible packet covers it, so hybrid abstains before encoding.

Returned `native_hms_status` is the execution evidence. `scored` includes
`bsc_similarity` and `bsc_dimensions`; `budget-exceeded` or `unavailable` preserves
lexical order without fabricated scores. The native budget is 200 candidates,
4,096 characters per query/document and 32,768 total characters. An empty
eligible candidate set abstains before encoding. The compatibility label
`retrieval_method=deterministic-fallback` can still accompany real BSC scoring.
Health's `native_hms` section describes the configured contract, not execution of
a particular query. With optional vectors, positive-vector ties use BSC;
provider failure or no positive signal retains lexical order with native score
metadata where scoring succeeded.

Reproduce the default Service, MCP, lexical CLI and authenticated HTTP controls:

```bash
python -m unittest tests.test_default_bsc_routing tests.test_native_hms_foundation -v
```

## OpenSearch authority

Do not confuse an OpenSearch **derived vector backend** for SQLite with the
separate [OpenSearch memory authority](opensearch-memory-authority.md).
`palimpsest-mcp-http --storage-backend opensearch` explicitly selects authority
mode (the default is `sqlite`); it uses its own authenticated loopback MCP app,
not SQLite Service dispatch, and refuses `--db`. In this mode, an active
OpenSearch document contains its content and unit vector
together, written on remember/correct. This mode requires a configured
embedding model, dimension and an authority mapping tied to the namespace and
workspace. It does not query SQLite, include a same-namespace global workspace
automatically, or use SQLite's provenance, lexical clause and policy machinery.

1. The authority validates the query (up to 4,096 characters) and limit
   (1–20, default 5), verifies the scoped index, and embeds the query. A
   query longer than 1,024 characters is split at paragraph, line, sentence
   and word boundaries into at most five bounded chunks of at most 1,024
   characters each; every chunk is embedded and searched, then evidence is
   merged by strongest score per document revision. Its MCP
   `prefetch=true` caps the limit at eight, **not** the SQLite category filter.
2. For `size=min(24, 3 × limit)` per branch, issue OpenSearch `match` on
   `content` (`minimum_should_match: 2<65%`), filtered vector k-NN, and, only
   if the query extracts entity keys, an exact `entity_keys` terms query. Each
   is scoped to namespace, workspace, active state and model. Unlike SQLite
   reranking, the k-NN branch can discover a row with no lexical seed.
3. Union candidate IDs, then perform real-time `_mget`. Keep only valid active
   records with at least one hit matching the read-back `_seq_no` and
   `_primary_term`; discard individual lane ranks for mismatched versions.
   A valid lexical rank or actual entity match can admit a row; otherwise it
   needs a still-current semantic hit and cosine at least `0.70`. A stale
   search hit cannot by itself resurrect a replaced or forgotten document;
   for a chunked query, the merged per-chunk survivors are re-read once more
   after the fan-out, so an early chunk hit cannot resurrect a revision
   corrected or forgotten while a later chunk was searched.
4. Recompute cosine and entity coverage on the current document and compute
   BSC in-process, not in OpenSearch. Batch BSC can retry per row; if still
   unscorable, fail the request. With `L=1/lexical_rank` (zero if absent),
   `C` the reported cosine rounded to eight decimals, `B` the reported raw
   BSC similarity, and `E` the fraction of query entity keys matched (zero if
   none), the score is:

   `round(0.30 × L + 0.40 × max(0, C) + 0.20 × max(0, B) + 0.10 × E, 8)`

   Sort descending by score then by ID. Semantic rank is diagnostic, not a
   reciprocal-rank term. This path does not use SQLite's rehearsal or policy
   rankers.

Rows report `opensearch-lexical+vector+bsc+entity-v1`, document `revision`,
`lexical_rank`, `semantic_rank`, and signal scores; the method name labels the
algorithm, not proof of an entity hit or even an entity query. The MCP envelope
uses `opensearch-authority-v1`, with `as_of=null`; it does not return SQLite
`citation-v1` or its reason trace. For example, `manage log rotation` has no
extracted entity keys, so it runs lexical and k-NN, not the entity query.
In a controlled fixture, `server rotates access logs` was returned with
`lexical_rank=null`, `semantic_rank=1`, and cosine `1.0` when only the k-NN
branch supplied it. BSC then scored that admitted row. The fixture controls
the embedding and candidate response; it does not measure semantic relevance.
A complete empty result is
`insufficient_evidence`; embedding errors, timed-out/partial shard responses,
incomplete readback or lost authority identity fail rather than silently
falling back to SQLite or empty success.

Source: [MCP HTTP mode selection](https://github.com/starhound/palimpsest-memory/blob/1466823/adapters/palimpsest_mcp_http.py#L315-L398),
[scope and mapping](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/opensearch_authority.py#L69-L166),
[current document checks](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/opensearch_authority.py#L175-L226),
[candidate union and fusion](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/opensearch_authority.py#L325-L427)
and [MCP envelope](https://github.com/starhound/palimpsest-memory/blob/1466823/adapters/opensearch_authority_mcp.py#L149-L159).
[Authority tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_opensearch_authority.py)
use fixture OpenSearch and embeddings to exercise write-time vectors, scope,
revision and stale-hit controls; [MCP tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_opensearch_authority_mcp.py)
exercise the authenticated application boundary, not live cluster relevance.

## Other retrieval surfaces, not extra hybrid lanes

* `embedding_search` with no configured pair uses a 64-dimensional signed
  token hash over up to 200 Store-admitted rows, sorting by dot product then
  ID if any score is positive; it does not run BSC or learn meaning. With the
  pair, it uses configured reranking with `min(50, max(10, limit))` candidates.
  See [implementation](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/research.py#L331-L362).
* `bsc_association_recall` and `bsc_sequence_recall` are explicit reviewed
  literal evidence reads, not inferred relationships/episodes and not called
  by `search_hybrid`. The optional projection rebuild is not required. The
  **experimental** `bsc_query_association` and `bsc_query_sequence` read a
  separate explicit projection table and are not a fallback or evidence of
  entailment. See [literal recall](engine-techniques.md#explicit-role-bound-association-recall),
  [experimental projection queries](engine-techniques.md#experimental-projection-queries-require-exact-vector-identity)
  and [source-admission tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_bsc_source_admission.py).
* `source_search` ranks authorized current **document chunks**, not memory
  facts. It picks up to 20 from the scoped FTS window and uses
  `0.65 × token Jaccard + 0.35 × (1+BSC)/2` if BSC scores, else Jaccard
  alone; no learned embeddings. It returns source/document/chunk revision
  citations. See [chunk search](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/knowledge_sources.py#L1820-L1944),
  [source tests](https://github.com/starhound/palimpsest-memory/blob/1466823/tests/test_knowledge_public_api.py)
  and [sources](sources.md).
* `code_task_context` searches repository-local lexical postings and builds
  bounded structural/code citations. It is not a memory vector or graph
  discovery branch. See [candidate generation](https://github.com/starhound/palimpsest-memory/blob/1466823/palimpsest/coding_search.py#L73)
  and [coding tools](coding.md).

## Preview and roll back the optional result policy

Admin-only `retrieval_policy_rollback_preview` and
`retrieval_policy_rollback_apply` review a bounded scope-authorized query window
and compare-and-swap a persistent optional result-diversity selection. The
absent selection preserves the normal routing; an explicit selection affects
otherwise unoverridden Service `search`/`search_hybrid`, while a per-request
policy, interval or subject selection bypasses it. The preview does not simulate
BSC or provider ranking and reports these as unsupported. It includes no source
content or labels. See the [preview and rollback contract](retrieval-policy-rollback.md).

## Compare presentation policies on a shared query window

`retrieval_policy_compare` is an admin diagnostic available through Service and
HTTP. It compares `lexical-v1` ordering with any explicit
`result-diversity-v1`–`result-diversity-v4` policy, or compares two diversity
configurations. Both arms consume the same authorized, query-supported window
at one fixed `as_of` instant. Normal `search_hybrid` defaults are unchanged;
BSC, embeddings, relationship policies, typo fallback and expansion policies
are outside this comparison version.

A complete response contains `arms.left` and `arms.right` with scoped IDs,
one-based ranks and a small allowlist of actual selection reasons. `deltas`
contains the union of those returned IDs: missing ranks are null, and
`rank_delta = left_rank - right_rank` is positive when the right arm moves a
record earlier. There is no quality winner. Diversity counters describe the
policy's presentation choices; source labels do not establish independent
authority. The response contains no fact text, source labels or raw query.
`query_sha256` binds the exact supplied query.

`corpus_revision` fingerprints the authorized query window, witness revisions,
ordering scores, scope, instant and current admission policy. It identifies
that comparison's corpus inputs, rather than a durable database-wide commit
number. A single SQLite read snapshot supplies both arms, including when a
concurrent writer commits. Another request can observe a newer window.

| Shared bound | Default / maximum |
| --- | --- |
| Returned records per arm | 5 / 20 |
| Candidate window | 256 admitted packets; a capacity refusal marks the comparison incomplete |
| Logical work across extraction and both selectors | 32,768 steps |
| SQLite work across the request | 200,000 VM instructions |
| SQLite value/record size | 16 KiB |
| Complete serialized JSON body | 32 KiB |
| Query | 2,048 UTF-8 bytes |

`candidate_limit`, `work_limit` and `sql_step_limit` can request smaller bounds.
Neither arm can reset the budget or choose a separate candidate limit. SQL write
and schema/attachment operations are denied on the comparison connection. The
operation creates no attribution, fact, vector or policy records, and calls no
embedding provider. It requires its own read snapshot and rejects a caller-owned
transaction or read session. Current freshness configurations above 100 rules
or 128-character versions/selectors are refused for bounded comparison.

If a candidate, work, row-size or output limit is reached, `complete=false` and
`truncation_reasons` explains the boundary. Both arms' results and deltas are
withheld so that a partial execution cannot look like a measured difference.
A refusal is separate from a complete empty result for an unsupported query.
These work/data limits do not promise a wall-clock deadline or total process
heap ceiling. Bounded reads require Python 3.11+ SQLite limit support; runtimes
without it receive an explicit refusal. The operation is not exposed through
MCP, CLI or the viewer in this version.

Run this synthetic example from the installed source checkout:

```python
import json
import tempfile
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

with tempfile.TemporaryDirectory(prefix="palimpsest-comparison-") as directory:
    store = Store(Path(directory) / "memory.sqlite3",
                  namespace="docs/demo", workspace="lab")
    service = Service(store, require_principal=True)
    service.security.provision("operator", "demo", "lab", "admin",
                               token="synthetic-demo-only-admin")
    principal = service.security.authenticate("synthetic-demo-only-admin")
    def call(operation, **arguments):
        return service.dispatch(operation, arguments, principal=principal)

    # Explicit confirmation is confined to these new synthetic fixture claims.
    for index, source in enumerate(("synthetic-a", "synthetic-a", "synthetic-b")):
        fact = call("remember", content="Cedar backup uses encrypted snapshots" + "." * index,
                    source=source, t_valid="2000-01-01T00:00:00Z")
        call("provenance_repair", id=fact["id"], user_confirmed=True)
    with store._connection() as db:
        before = tuple(db.iterdump())
    report = call("retrieval_policy_compare", query="Cedar backup", limit=2,
                  left_policy={"version": "lexical-v1"},
                  right_policy={"version": "result-diversity-v2", "relevance_floor": 0.5},
                  as_of="2030-01-01T00:00:00Z")
    assert report["complete"]
    with store._connection() as db:
        assert before == tuple(db.iterdump())
    print(json.dumps({key: report[key] for key in (
        "complete", "corpus_revision", "deltas"
    )}, indent=2))
```

For HTTP, send the same operation and arguments to `/v1/dispatch` using an
existing scoped admin credential. See the [operation catalog](reference/operations.md)
for fields. The executable negative controls are
`python -m unittest tests.test_retrieval_comparison -v`.

## Diagnosing missing recall

Check these in order before changing thresholds:

1. **Availability:** does authenticated health succeed? Is a failure reported explicitly?
2. **Scope:** is the current principal querying the intended namespace/workspace?
3. **Eligibility:** inspect lifecycle, provenance, stale/conflict and suppression state.
4. **Support:** does the query match supported lexical, clause or typed-entity evidence?
5. **Filters and limits:** verify the requested time, policy, cursor and budget contracts.
6. **Controls:** prove one known eligible positive and one unrelated negative query.

Do not lower thresholds just to make a favored example appear. A returned claim still needs independent task-level verification when used for a consequential decision.

<div class="pm-next" markdown>
[← Architecture](architecture.md) [Next: techniques and algorithms →](engine-techniques.md) [Use the local viewer](local-ui.md)
</div>

### Freshness CLI acceptance on hosted interpreters

The isolated freshness CLI regression preserves `LD_LIBRARY_PATH` when supplied
by the Python runtime, while refusing to inherit service/provider credentials.
This matters for hosted `setup-python` builds whose shared `libpython` is outside
the system loader path. The test still executes both a refused overflowing policy
(with no database creation) and a finite policy with parsed successful health.
A loader failure is a harness/setup failure, not evidence of policy refusal.

## Inspect the returned search snapshot

Lifecycle labels come from each returned result. An unknown or absent value
stays unknown, and “No recorded conflict” does not establish agreement. Category,
freshness and provenance filters narrow only the retained response rows. The
original returned order, rank and IDs remain intact. Zero visible rows after a
local filter does not mean the engine returned no results.

The search receipt previews the submitted query, exact returned IDs and
validated scope/retrieval metadata from that same successful response. It
excludes statement content and does not infer a timestamp from the browser’s
clock. Review the query and scope before explicitly copying them. Clipboard
failure leaves selectable text and reports failure. A transient search failure
can retain the previous response under its original query; permission loss
withdraws protected rows and receipts.

Memory statements and passage context are labeled separately. The current
memory-search API returns an exact citation handle rather than a source-passage
excerpt, so passage context is shown as not returned. The UI does not substitute
the statement, synthesize missing evidence or fetch a provider passage silently.
