# OpenSearch and other routes

Compare authority search with other retrieval surfaces.

## OpenSearch authority { #opensearch-authority }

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

## Other retrieval surfaces, not extra hybrid lanes { #other-retrieval-surfaces-not-extra-hybrid-lanes }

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

[← Retrieval](retrieval.md) · [Next: Missing recall and policy comparisons →](retrieval-diagnosis.md)
