# Contextual token late interaction (`palimpsest.cog_token`)

Opt-in, derived, disposable index that scores a query against records by
**per-token contextual MaxSim** (ColBERT-style late interaction). Nothing here
is a source of truth: every result is a `{id, revision}` reference that the
integration layer must re-resolve against its own authorized records.

* Every real token of a text keeps its own contextual vector (no pooling, no
  clause splitting). One encoder call embeds a *batch of whole texts*.
* Padding and special tokens (`[CLS]`, `[SEP]`, `[PAD]`) are masked by the
  library, whatever the encoder reports.
* Score: `mean over query tokens i of max over doc tokens j of cos(q_i, d_j)`,
  vectors L2-normalized (re-normalized after dequantization). Range `[-1, 1]`.
* Recalled text is only ever tokenized and embedded. It is never executed,
  evaluated, interpolated into SQL, or echoed back in results.

## Calling it

```python
from palimpsest import cog_token
result = cog_token.dispatch(db, ("ns", "ws", "principal"), "search", payload)
```

* `db`: `sqlite3.Connection`, default tuple row factory (a `sqlite3.Row` factory
  also works). The module never commits, never calls `executescript`, and never
  opens its own transaction. Tables are created with `CREATE TABLE IF NOT
  EXISTS` on every call; SQLite DDL is transactional, so a caller rollback also
  removes tables created in that transaction.
* `scope`: tuple of exactly three nonempty strings
  `(namespace, workspace, principal)`, trusted from the integration. Every row
  and every query is keyed by all three.
* `op`: one of the operations below. `payload`: JSON object.
* Returns a JSON-serializable dict: `{"ok": true, "op": ..., ...}` or
  `{"ok": false, "op": ..., "error": <code>, "message": <text>}`. Validation
  and policy failures never raise and never partially write (validation and
  encoding happen before any write).

Error codes: `invalid_scope`, `unknown_operation`, `invalid_argument`,
`invalid_record`, `invalid_ref`, `limit_exceeded`, `empty_query`,
`unknown_encoder`, `encoder_unavailable`, `encoder_failed`, `corrupt_index`,
`schema_mismatch`.

### Records and references

`payload["records"]` is the list of **already authorized, live** records:
`{"id": str, "revision": str, "content": str, "metadata"?: object}`. Unknown
keys are rejected; duplicate ids are rejected; `metadata` is validated as an
object and ignored (not stored). Limits: 2000 records/call, 20000 content
chars, 256 chars per id/revision.

A reference is exactly `{"id": str, "revision": str}`. A derived hit is only
returned if the live record has that id, the same revision, **and** the same
content SHA-256 as was indexed, and the row was built by the same model
fingerprint. Anything else fails closed (excluded, reported, never returned).
An id absent from `records` is treated as not live (wrong scope, deleted, or
unauthorized — indistinguishable by design).

### Operations

| op | payload | result |
|----|---------|--------|
| `status` | `encoder?` | `schema_version`, `pipeline`, `usage`, `by_fingerprint[]`, `limits`, `encoder?` |
| `index` | `records`, `encoder?`, `max_docs?`, `max_bytes?`, `max_tokens_per_doc?` | `indexed[{ref,tokens,bytes}]`, `unchanged[]`, `rejected[{ref,reason}]`, `evicted[]` (+ `_count`s), `usage`, `timing_ms.encode` |
| `search` | `records`, `query`, `k?`=5 (1..50), `min_score?`, `explain?`, `candidates?[refs]`, `encoder?` | `results[{ref,score,matches?}]`, `scanned`, `scanned_vector_bytes`, `query_tokens`, `excluded{stale,model_mismatch,unindexed,candidates_not_live (+_count)}`, `timing_ms{encode_query,maxsim}` |
| `verify` | `records`, `refs[]`, `encoder?` | `results[{ref,status}]`, status ∈ `valid`, `stale`, `missing`, `unindexed`, `model_mismatch` |
| `cleanup` | `records`, `deleted?[id or ref]`, `authoritative_full?`, `purge_foreign_models?`, `encoder?` | `removed[]`, `removed_count`, `reasons{}`, `usage` |
| `remove` | `refs[]` | `removed_count`, `not_found_count`, `usage` |

Notes:

* `search` only considers ids present in `records` (and in `candidates` when
  given). It does not index; unindexed ids are reported under
  `excluded.unindexed`. Call `index` first (unchanged records are skipped by
  revision + content hash + fingerprint). If a replacement is rejected as
  empty, tokenless or too large, indexing removes the previous scoped document
  and its wordpieces and vectors before applying quotas.
* `explain: true` adds, per query token, the best-matching doc token string
  and similarity. Token strings are model wordpieces (e.g. `##ing`), a small
  derived disclosure; leave it off if that matters.
* `cleanup` removes: rows whose id is in `records` with a different
  revision/content (**stale**); ids in `deleted`; with `authoritative_full:
  true`, every scope row whose id is not in `records` (only pass this when
  `records` is the complete live set); with `purge_foreign_models: true`, rows
  whose fingerprint differs from the selected encoder's. Run it after
  integration-side edits/deletes. Rows in other scopes are never touched.
* Ties in score are broken by ascending id (deterministic).
* `encoder` selects a registered encoder by name; default
  `$COG_TOKEN_ENCODER` or `hash-context-v1`.

### Bounds and storage accounting

Per scope: `max_docs` (default 2000, hard 20000), `max_bytes` (default 64 MiB,
hard 256 MiB), `max_tokens_per_doc` (default 128, hard 256; also capped by the
encoder). Payload values can only tighten up to the hard ceilings. After each
`index`, the oldest-indexed documents (lowest sequence, FIFO, not LRU) are
evicted until within `max_docs`/`max_bytes`; a single document larger than
`max_bytes` is rejected as `too_large`. Queries are capped at 64 tokens.

Storage per document = one blob of `n_tokens * dim` int8 values (symmetric
per-vector scale) + `n_tokens` float32 scales, i.e. `dim + 4` bytes/token,
plus a JSON list of token strings (~9 B/token measured). `usage` /
`status` report `documents`, `tokens`, `vector_bytes`, `token_text_bytes`,
`total_bytes`; these equal `SUM(LENGTH())` over the tables (tested). SQLite
page/index overhead is not counted.

### Tables

`cog_token_meta` (schema version), `cog_token_doc` (scope, doc_id, revision,
content_sha256, fingerprint, dim, n_tokens, byte counts, seq),
`cog_token_vec` (scope, doc_id, vector blob, token strings). All derived and
safe to drop; `schema_version` mismatch fails closed.

## Encoders and model fingerprints

Each row stores `"<encoder fingerprint>|ct1-l2-int8sym"`. Searching with a
different encoder/model/runtime version never mixes spaces: such rows are
reported as `model_mismatch`, and can be purged (`purge_foreign_models`) or
replaced by re-indexing.

* `hash-context-v1` (default, no dependencies): deterministic lexical stand-in
  with 32-dim context-mixed hashed vectors. For offline tests and plumbing
  only; **not semantic**.
* `onnx-minilm-l6-v2`: `sentence-transformers/all-MiniLM-L6-v2` at revision
  `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` (Apache-2.0), `onnx/model.onnx` +
  `tokenizer.json`, via onnxruntime (CPU) and `tokenizers`. 384-dim last hidden
  state of every token, max 128 tokens/text (truncated). Pinned SHA-256 values
  (checked at load; mismatch = `encoder_unavailable`):
  * model.onnx `6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452`
  * tokenizer.json `be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037`

  Only data files are fetched (ONNX protobuf and JSON); no remote code, no
  `trust_remote_code`, no pickle. Note this checkpoint was trained for pooled
  sentence embeddings; using its token states for MaxSim is a baseline, not a
  tuned late-interaction model.
* Custom encoders: subclass `Encoder` (`name`, `fingerprint`, `dim`,
  `max_tokens`, `encode(texts) -> [TokenEncoding]`) and call
  `register_encoder(name, instance_or_factory)`. Raise `EncoderUnavailable` from
  a factory when deps are missing.

### Managed runtime, pinned model location and safe activation (0.20)

The managed installer's dedicated venv (`palimpsest-memory[all]`) now includes
the `semantic` extra: `numpy`, `onnxruntime` (CPU provider) and `tokenizers`, on
platforms that publish wheels (Linux/Windows x86_64 and arm64, macOS arm64). It
is absent from `--minimal` and from a plain `pip install`. **No weights are
downloaded at install time and no environment variable is needed.**

The pinned files live in a private (0700) per-user directory,
`~/.local/share/palimpsest/models/onnx-minilm-l6-v2/1110a243fdf4/`. They are
fetched only after a human confirms, from the pinned HuggingFace revision, are
checked for size and SHA-256 before the directory is moved into place, and
are re-verified when the encoder loads. `COG_TOKEN_MODEL_DIR`/`COG_TOKEN_DEPS`
remain optional operator overrides. There is no hash-encoder fallback: without a
verified model, `onnx-minilm-l6-v2` operations return `encoder_unavailable`.

Helpers for the Hermes bridge (`cog_token.helper_signatures()` returns these
signatures as JSON):

| Helper | Purpose |
| --- | --- |
| `report(db=None, scope=None, model_dir=None)` | Read-only states. `runtime.state`: `ready`, `missing_dependencies`, `unsupported_platform`. `model.state`: `absent`, `incomplete`, `corrupt`, `verified`. `index.state`: `empty`, `needs_rebuild` (other fingerprint), `mixed`, `current`. |
| `install_model(model_dir=None, *, confirmed=False, fetch=None, disk_usage=None)` | Download + verify. Does nothing unless `confirmed is True`; checks free space first; failure leaves any existing directory unchanged. |
| `activate_encoder(model_dir=None)` | Verify and enable the encoder in this process; fails closed. |
| `stage_reindex(db, scope, *, bound_ids, snapshot, confirmed=False, model_dir=None, fetch=None, disk_usage=None, semantic=None)` | Confirmed download + rebuild of the explicitly bound ids that `snapshot(ids)` still authorizes. |

`stage_reindex` builds the new index in a private staging database, then swaps it
in one SAVEPOINT that asks `snapshot` again before and after the write. Any
revocation or change, corrupt or unverifiable weights, low disk space, encoder or
snapshot error rolls everything back, so the prior working index is unchanged and
the swap never leaves rows of two fingerprints. Without `confirmed=True` it
returns the plan (`confirmation_required`) and changes nothing. It commits only
when the caller has no open transaction.

Tests: `python -m unittest tests.test_cog_token_runtime -v`. The real-model cases
reuse a verified local fixture (`COG_TOKEN_FIXTURE_MODEL`, `COG_TOKEN_FIXTURE_DEPS`;
default `~/.local/share/palimpsest-cogtoken/`) and download nothing; they skip when
it is absent unless `COG_TOKEN_REQUIRE_REAL=1`.

### Setting up the real model (isolated, outside the repo)

```bash
ROOT=$HOME/.local/share/palimpsest-cogtoken
python3 -m venv $ROOT/env
$ROOT/env/bin/python -m pip install --only-binary=:all: numpy onnxruntime tokenizers
mkdir -p $ROOT/model
R=1110a243fdf4706b3f48f1d95db1a4f5529b4d41
B=https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/$R
curl -sSL --fail -o $ROOT/model/model.onnx     $B/onnx/model.onnx
curl -sSL --fail -o $ROOT/model/tokenizer.json $B/tokenizer.json
export COG_TOKEN_DEPS=$ROOT/env/lib/python3.14/site-packages   # operator-set, never from payload
export COG_TOKEN_MODEL_DIR=$ROOT/model
export COG_TOKEN_ENCODER=onnx-minilm-l6-v2                     # optional default
```

`COG_TOKEN_DEPS` is appended to `sys.path` only when set (same CPython minor
version as the host interpreter is required for the compiled wheels).
`COG_TOKEN_THREADS` (default 4) sets onnxruntime intra-op threads. If `numpy` is
importable (e.g. via `COG_TOKEN_DEPS`) MaxSim uses it; otherwise a pure-Python
path is used (identical results to ~1e-4, tested, but ~25x slower).

## Tests and commands

```bash
PY=~/.local/share/palimpsest/releases/v0.19.0-c32217a/.venv/bin/python

# offline unit tests (no model, no deps); real-model tests skip
$PY -m unittest tests.test_cog_token -v

# exact real-model run (fails instead of skipping), writes latency/bytes JSON
COG_TOKEN_REQUIRE_REAL=1 COG_TOKEN_DEPS=... COG_TOKEN_MODEL_DIR=... \
COG_TOKEN_REPORT=/tmp/cog_token_report.json $PY -m unittest tests.test_cog_token -v
```

The real-model tests check: model/tokenizer pins; special/padding positions are
masked and real-token vectors are invariant to batch padding (cos > 0.999);
the same word (`bank`) gets different vectors in different sentences
(cos < 0.9); and 6 synthetic query/sentence positive controls return the
intended document at rank 1, plus stale-revision exclusion with the real model.

## Measured (this host, 8 cores, CPU, onnxruntime 1.32, numpy 2.5)

Synthetic random-vocabulary sentences, 12-24 words, 128-token cap; single run,
not a benchmark suite.

| set | docs | tokens | vector bytes | total bytes | B/token | index | search (median / max) |
|-----|------|--------|--------------|-------------|---------|-------|----------------------|
| 6 hand-written sentences | 6 | 82 | 31,816 | 32,414 | 395 | 14 ms (12 ms encode) | 2.1 ms / 2.7 ms |
| 300 random-vocab sentences | 300 | 6,226 | 2,415,688 | 2,468,896 | 397 | 1.41 s (~4.7 ms/doc) | numpy 25 ms / 32 ms; pure Python 599 ms / 874 ms |

Search latency scales linearly with the number of supplied+indexed records
(numpy: roughly 0.08 ms/doc here), plus ~2.5 ms for the query encode.

## Limitations

* **No retrieval-quality claim.** The only evidence is the 6-query synthetic
  top-1 fixture (6/6) which exists as a regression/positive control. No held-out
  or comparative evaluation was run, and MiniLM-L6 token states were not
  trained for MaxSim.
* Search is an exact scan of the live records the integration supplies (no ANN
  index); cost is linear in that set. Keep `records` bounded (2000 hard cap per
  call) or pre-filter and pass `candidates`.
* The default encoder is lexical; the real model needs the optional isolated
  environment above and a matching Python minor version.
* int8 quantization loses a little precision (tested dot with original > 0.99
  per vector); eviction is FIFO by index order; truncated texts (128 tokens)
  are only partially represented.
* `status` aggregates are per scope only; there is no cross-scope accounting
  here. SQLite overhead is excluded from byte counts.
* The module trusts the scope tuple and the supplied records; authorization of
  those inputs is the integration's job.
* The [opt-in sidecar](site/cognition.md#invalidation-and-erasure) validates
  exact bindings and prunes invalidated token rows on access. This low-level
  API has no source watcher. Other callers must validate `records`, arrange
  cleanup on edits/deletes, and keep diagnostics out of public responses.

## Bounded retrieval (`search_bounded` / `bounded_search`)

`search` with no `candidates` scores every supplied live record (a full vector scan). The product path
(`cognition` `token.search` without `candidates`, and the `semantic` retrieve channel) now uses
**bounded retrieval** instead; `token.search` with explicit `candidates` accepts at most 10 refs.

1. **Selection** - one SQL statement over the scope's inverted index (`cog_token_term`: distinct encoder
   wordpieces per document, keyed by namespace/workspace/principal/term/doc) picks the top
   `max_candidates` (<=10, default 10) documents by `sum(1/df)` over the query's wordpieces
   (ties by id; rows of other scopes and other model fingerprints cannot take a slot) and loads only
   those documents' vectors.
2. **Validation** - when candidates exist, `resolve(ids)` is called once with those <=10 ids and returns the live
   `{id, revision, content}` records. Candidates that are absent, another revision or other content are
   excluded (fail closed) and flagged by `needs_cleanup`.
3. MaxSim is computed only on the survivors; at most `k` (<=5, default 5) `{ref, score}` are returned.
   Requests above the ceilings fail with `invalid_argument`.

Python: `cog_token.bounded_search(db, scope, payload, resolve)`. JSON op `search_bounded` takes `records`
and resolves from them (no store access). Result extras: `candidates`, `logical_reads`, `reads`,
`scanned_vector_bytes`, `excluded{stale_count,not_live_count}`, `needs_cleanup`, `timing_ms`.

Maintenance: postings are written by `index`, deleted with their document by every removal path
(replace, rejected replacement, quota eviction, `cleanup`, `remove`), roll back with the transaction,
and are backfilled from stored tokens (no re-encode) for older sidecars on the next `index`. `status`
reports `posting_rows`. Postings hold the same wordpieces already stored in `tokens_json`.

**Snapshot vs callback.** The product uses `search_bounded` with the authorized snapshot. Only
postings matching its IDs, revisions and content hashes in the current scope and model contribute
to either `df` or the candidate limit. Resolution here is in memory. In contrast, `bounded_search`
with only a callback learns visibility *after* selection. Until cleanup, stale postings can bias
its frequencies and take slots, though stale hits are discarded. Do not use the callback alone
for visibility-sensitive ranking. Neither path recovers documents without overlapping wordpieces.

**Measurement scope.** `benchmarks/traces/bounded/RESULTS.md` measures the frozen callback harness,
not CLI latency or total source reads. The CLI checks ownership, snapshots the entire binding
(up to 32 IDs) before ranking and rechecks it before disclosure. `token.search` may rerank once
and recheck again on change; the 10-vector-document and 5-result ceilings apply per ranking pass.
Whole-set routing refuses invalidated bindings. Cache cleanup is transactional, not the ranking gate.

On the 200-case benchmark, pooled recall@5 was 0.687 without abstention (50/50 negative queries
returned hits) and 0.293 with the prior top-hit threshold (0/50); neither reached 85%. Automatic
semantic routing instead requires **each** score to exceed 0.6808. The traces do not measure this
per-hit rule. Explicit `token.search` is a ranking, not an answerability check; set `min_score`
to filter it.

## Opt-in nonlexical candidate discovery

`index` with `semantic: true` also stores one centered mean-vector summary per document, partitioned by
deterministic k-means cells (`cog_token_sem`, `cog_token_semmeta`; same lifecycle and transaction as postings).
`search_bounded` / `token.search` with `semantic: true` probes 3 cells, reads at most 192 summaries (never token
vectors) after the authorized-snapshot filter, and reserves at most 5 of the 10 candidate slots for them. Default is
off; if the model is not built or belongs to another encoder the call falls back to lexical. Only internal diagnostics report
`semantic.status = "not_built"`. `abstain: true` (requires `semantic`) applies a rejection rule calibrated on
development data only; it fails closed.

Measured on the reused 200 cases (see [operator checks](site/cognition-operations.md)): discovery lifts pooled recall@5 from
0.687 to 0.953 at p95 ~20 ms, but without rejection every negative query returns hits (50/50). The frozen rule leaves
4/50 false returns at 0.660 recall. The 85%/0-false-return goal is not met, so this stays optional and off by default.
