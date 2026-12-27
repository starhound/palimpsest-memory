# Source selection and semantic discovery

## Default selection and routing

`select(query, budget, principal=None)` is an explicit, read-only selector over the existing authorized source search path. It does not create or bind a sidecar, use semantic discovery, or consult a cached index. Selection is bounded by visible candidate fields and reports ordered exact revisions plus a reproducible digest. Binding remains a separate confirmed action that revalidates scope, backend and revisions. See [bounded read-only selection](cognition-working-set.md#bounded-read-only-selection).

`retrieve` runs selected providers, not caller-supplied rankings. Lexical overlap and episode citations are available by default. Add `valid_at` (optional `known_at`) to select timeline references, or `plan` with `procedure_id`, `version` and `context` for applicable procedure and observation references. `semantic: true` selects the existing routed token provider after token indexing. Time and plan use intervals and preconditions, not word overlap. `max_routes` defaults to 3; 5 includes all routes. `max_candidates`, `limit` and `timeout_ms` bound fusion. Deadlines are cooperative and do not bound authority reads.

## Contextual token indexing (opt-in)

`token.index` is a confirmed write that stores local wordpieces and quantized vectors. It requires `onnxruntime`, `tokenizers`, and optionally NumPy. Configure `COG_TOKEN_MODEL_DIR` with `onnx/model.onnx` saved as `model.onnx` and `tokenizer.json` from `sentence-transformers/all-MiniLM-L6-v2` revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`; both hashes are checked. There is no download or hash-encoder fallback.

This is exact MaxSim over 384-dimensional contextual states (128 document and 64 query token limits), not ANN or a model trained for late interaction. `token.search` accepts `query`, optional `k`, `min_score` and `explain`. Without explicit candidates, only authorized, current postings count toward term frequencies and the ten candidate slots. Each bounded pass returns at most five hits. Full working-set authorization checks are not capped by these candidate limits. The opt-in semantic route admits individual scores above 0.6808; other routes can still return matches. Direct token search ranks without a default cutoff.

## Experimental nonlexical discovery

The separate partition-based experiment and its rejection rule are **Experimental**, and remain off unless explicitly requested. Indexing alone does not activate discovery. The evaluation did not meet its joint quality target; read [operator checks and measured results](cognition-operations.md) before any private trial. Do not combine discovery options with explicit `candidates`. An unavailable response is not evidence of absence, and `abstained: true` indicates the rule discarded a nonempty ranking—not a guarantee about every hit. Inspect citations.

No default retrieval or agent/UI/background behavior changes as a result of token indexing. See also [scale and limits](cognition-scale.md).