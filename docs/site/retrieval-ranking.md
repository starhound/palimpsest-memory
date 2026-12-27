# Ranking and context budgets

Choose an operation, add optional embeddings and verify BSC scoring.

## Choose the operation { #3-choose-the-operation }

| Operation | Use it when… |
| --- | --- |
| `search` | You need scoped fact search with supported temporal/relationship filters |
| `search_hybrid` | You need context-oriented retrieval with bounded optional enrichment |
| `search_page` | You need cursor-based browsing with a preserved query/filter binding |
| `context_packet` | You need a byte-bounded evidence packet and attribution metadata |
| `retrieval_diagnostics` | You are authorized to inspect bounded filtering/eligibility diagnostics |

The [API guide](api.md) explains entry points; the [operation catalog](reference/operations.md) provides exact accepted fields. Not every transport exposes every operation.

### Choose one policy, not a stack of rankers { #choose-one-policy-not-a-stack-of-rankers }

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

### Native SQLite ordering and revisions { #native-sqlite-ordering-and-revisions }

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

## Add optional embeddings deliberately { #4-add-optional-embeddings-deliberately }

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

## Build bounded context { #5-build-bounded-context }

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

### Read the receipts, not just the result count { #read-the-receipts-not-just-the-result-count }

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

## Verify default native BSC scoring { #verify-default-native-bsc-scoring }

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

[← Retrieval](retrieval.md) · [Next: OpenSearch and other routes →](retrieval-routes.md)
