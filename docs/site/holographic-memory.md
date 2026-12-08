# Holographic Memory and Binary Spatter Codes

Palimpsest uses Binary Spatter Codes (BSC), a binary form of hyperdimensional
computing or vector-symbolic architecture, to compare text and encode some
explicit symbolic structures. “Holographic” here means that a pattern is spread
across many bits, not that the engine records an agent’s thoughts or learns a
model of the world. The original scoped record and its provenance remain the
basis for a citation. A similarity score cannot approve, verify, or create one.

## Three things to keep separate

| Thing | What it tells you | What it cannot tell you |
| --- | --- | --- |
| **BSC text code** | How similar two deterministic patterns of words and character trigrams are | Whether the texts have the same meaning, are true, or are eligible for recall |
| **Provider embedding** | How close two numeric vectors are in one configured model’s space; compatible model and dimensions matter | Whether a match supports a claim or whether its source is current or authorized |
| **Cited source evidence** | Which admitted record and revision the engine returned; inspect its provenance, applicability, and conflicts | Independent verification that the statement is true |

The native text code is **8,192 bits**: 1,024 bytes packed, or 2,048 hex digits
when returned at full width. Internally it is a Python nonnegative integer,
with leading zero bits implicit. It is not 8,192 floating-point components.
Other sizes accepted by the primitive API do not change the native text policy.

## Encoding and operators

- **Atom.** SHAKE-256 expands a case-sensitive UTF-8 symbol under the versioned
  prefix `palimpsest:bsc:atomic:v1` followed by a NUL byte. The same symbol and
  dimension yield the same code without a model, training, or random seed.
- **Text.** `encode_text` lowercases text, replaces non-alphanumeric,
  non-whitespace characters with spaces, and splits on whitespace. It votes
  once per occurrence of a `word:` atom and once per occurrence of a `trigram:`
  atom from the space-joined words padded with one space at each end. Trigrams
  can cross word boundaries. Punctuation-only input cannot be encoded. Spelling
  overlap can help, but a similar code need not preserve negation or meaning,
  and a paraphrase may share few cues. Different records can have identical
  codes, including when they normalize to the same text.
- **Bundle.** Each bit takes the majority vote; duplicates count. Tied bits
  come from a SHAKE-256 digest of the sorted multiset, including its dimension
  and size in the digest prefix. The bundle is order-independent, lossy, and
  not associative: bundling sub-bundles need not equal bundling all inputs.
  Competing components can interfere. Keep the original records.
- **Bind.** `a XOR b` is reversible with the same key but commutative. To
  distinguish roles, use distinct atoms for a subject, relation, and value.
  Binding is not encryption, and codes or hashes are not anonymization.
- **Permute.** Rotate the fixed-width code left by a position modulo the bit
  dimension; rotate right to undo it. This tags position before binding or
  bundling. Inverting a rotation does not undo a lossy majority bundle.
- **Compare.** Hamming distance is `popcount(a XOR b)`; normalized distance
  divides it by the bit dimension `d`. Bipolar Hamming similarity is
  `1 - 2 * distance / d`: identical is `1`, independent pseudorandom codes tend
  toward `0`, and complements score `-1`. Even `1` is not confidence or truth.

### Run a small worked example

From a source checkout, run this with Python 3.10 or newer. No database,
credentials, provider, or network is needed.

```bash
PYTHONPATH=. python - <<'PY'
from palimpsest.holographic import (
    DEFAULT_DIMENSIONS, atomic, bind, bundle, encode_text, permute,
    similarity, unpermute,
)

d = DEFAULT_DIMENSIONS
assert d == 8192
subject, relation, value = map(atomic, ('subject:Maple', 'relation:owner', 'value:Rin'))
key = bind(subject, relation)
positioned = permute(value, 3)
encoded = bind(key, positioned)
assert unpermute(bind(encoded, key), 3) == value
assert bundle([subject, subject, relation]) == subject

query = encode_text('Maple, review!')
assert query == encode_text('maple review')
assert similarity(query, query ^ 1) == 1 - 2 / d
for label in ('maple review', 'maple backup', 'ocean tide'):
    code = encode_text(label)
    print(f'{label}: distance={(query ^ code).bit_count()}, similarity={similarity(query, code):.6f}')
PY
```

```text
maple review: distance=0, similarity=1.000000
maple backup: distance=3003, similarity=0.266846
ocean tide: distance=4132, similarity=-0.008789
```

These readings measure encoded overlap, not a recommendation. The role strings
and rotation illustrate the operators; they are not the versioned on-disk
association or step formats. The example does not run candidate admission or recall.

## Where the code enters recall

For **local SQLite**, ordinary `search` uses lexical and bounded typed-entity
support checks, not BSC. Native `search_hybrid` first admits a bounded window
of evidence through `Store.search`, then scores the query and those complete
texts. It does **not** search all stored codes or recover candidates omitted by
that first window. The Store normalizes lexical and BSC scores and mixes them
with entity match (`0.50` lexical, `0.35` BSC, `0.15` entity), then combines that
mix at `0.95` with a `0.05` bounded rehearsal term. These are heuristics, not
probabilities. `bsc_similarity` is raw bipolar similarity; `holo_score` is its
`[0, 1]` mapping for the Store’s fusion.

The usual SQLite Service path without an embedding provider/index uses that
native mix and labels rows `deterministic-fallback`. With both configured, the
vector path starts from admitted lexical candidates, also computes native BSC,
and sorts primarily by cosine when there is a positive vector signal. BSC
breaks equal vector scores; lexical candidate order breaks remaining ties.
This mode is labeled `deterministic+vector-rerank`.
Vector failure or an all-nonpositive batch retains lexical order, not native
fusion order, even if BSC metadata is attached. Explicit policy, subject, and
interval paths do not silently add BSC reranking. An `as_of` instant alone is
not such a bypass. Look at `retrieval_method` **and** `native_hms_status`, not
just a mode label: `scored` says the BSC computation ran, not that it decided
the rank. `native-hms-v1` identifies the scorer; `bsc-encode-text-v1` identifies
the text representation in inspection responses. The `health` description is
configuration/policy metadata, not a receipt for a particular query.

The native scorer budgets **200 candidates, 4,096 characters for each query or
candidate, and 32,768 characters total including the query**. Native-only
SQLite ranking keeps lexical order if that batch is `budget-exceeded` or
`unavailable`; it does not invent a score, truncate source text, or score just
some rows. Configured embedding reranking can still use a valid positive cosine
signal for admitted rows. An empty eligible set is different: the canonical SQLite Service reports
`retrieval_status=insufficient_evidence` and
`abstention_reason=no_eligible_evidence`. No match is not proof of absence.

The separate [OpenSearch authority](opensearch-memory-authority.md) starts with
a bounded union of lexical, semantic-vector, and entity candidates. After scoped
current-document readback it computes BSC on the surviving text. Its ranking
uses `0.30` reciprocal lexical rank, `0.40` positive cosine, `0.20` positive BSC
and `0.10` entity match (negative similarity contributions clamp to zero).
It labels rows `opensearch-lexical+vector+bsc+entity-v1`; it retries BSC scoring
per row when a batch cannot be scored and fails the read if BSC is still
unavailable. This is not the SQLite optional-vector reranker.

## Routes, persistence, and maturity

“Public” below means exposed by this source on the named surface, subject to
its authentication and policy. It does not mean enabled in a deployment or
validated for production model-task gains.

| Route | State used or persisted | Maturity and boundary |
| --- | --- | --- |
| SQLite `search` / `search_hybrid` (Service/HTTP; MCP `memory_search` / `memory_search_hybrid`); local `palimpsest-cli search` / `search-hybrid` | Scoped SQLite source records and indexes; hybrid may read validated `native_bsc_projection`, with request-local encoding on a miss. The CLI hybrid route is native Store hybrid, not provider reranking. | Ordinary recall routes. Only hybrid uses the native text scorer, with policy and fallback exceptions above. |
| SQLite `bsc_association_recall` / `bsc_sequence_recall` (Service/HTTP, `memory_`-prefixed MCP tools, separate CLI commands) | Original eligible literal records; request-local role/step bindings or validated `native_bsa_projection` / `native_bsq_projection`. | Explicit source-authorized reads; not called by general hybrid recall. Matching literals and their citations, not prose extraction. |
| SQLite `bsc_rebuild` (`memory_bsc_rebuild`, `bsc-rebuild`) | Explicit write of derived text codes for 1–200 selected eligible facts, with role/step bindings where the literal formats apply. `projected` counts text rows, not bindings. | Operator-selected materialization; no approval, automatic backfill, or read-time repair. |
| OpenSearch authority `memory_search_hybrid` | OpenSearch documents with provider vectors and entity keys; BSC computed during recall, not read from SQLite tables. | Separate authority surface, not a setting that turns SQLite projections into an OpenSearch index. |
| Local viewer inventory codes (`/api/atlas-representations` → `memory_representations`) and query snapshot (`brain_map` / `memory_brain_map`, `include_bsc=true`) | Read-only, bounded display codes: atlas may reuse a matching text projection; query snapshot computes its own. Neither writes one. | Inspection, not ranking or activity. Explicit **Run recall** is a separate hybrid request in the local viewer. |
| Experimental `bsc_put_association` / `bsc_put_sequence` and matching `bsc_query_*` (Store, Service/HTTP, MCP and Python clients) | Explicit `bsc_projections`; optional `bsc_source_bindings_v1` ties a linked projection to a source snapshot. Standalone rows are synthetic. | Experimental, not cited literal recall. Exact scope/key/dimension checks and a source hash do not prove that caller-supplied fields are stated by the source. |
| Python `HolographicIndex`, `encode_sequence`, `FastCleanup` | In-memory role matching, position-permuted bundle, or implicit Hadamard codebook respectively. | Experimental utilities, not automatic indexing, a persistent associative corpus, or default recall. |

Explicit association recall treats the subject and relation as literal role
data on both backends. When the pair carries no ordinary query signal (for
example two function words), SQLite uses a literal query and the OpenSearch
authority's native candidate discovery does the same instead of applying
ordinary query preparation. Case-sensitive role equality and the existing
candidate window still decide what is returned.

## Follow one record through the system

1. **Capture and review.** Capture can leave a pending candidate. Use the
   ordinary review/provenance workflow; encoding or writing a pipe-delimited
   string does not approve it. The local Store persists source text and
   revision, provenance, visibility, lifecycle, and retention state separately
   from derived codes.
2. **Read and rank.** Scope, visibility, support, conflict, provenance,
   applicability, retention and any prefetch restrictions constrain what can
   be returned. For role recall a reviewed `Maple | owner | Rin` matches exact
   case-sensitive subject and relation. For step recall `Maple | step:3 | Review`
   means a declared position (integer `0`–`255`, no leading zeros), not verified
   chronology. Association binds distinct role atoms (`subject XOR relation XOR
   value`); sequence binds the episode atom to a value rotated by its literal
   position. A step is independently bound, not part of a lossy whole-sequence
   bundle. Either read filters a scoped lexical window of at most 64 candidates
   and returns up to 32 cited matches. An exact binding round-trip scores `1.0`
   mechanically. No eligible literal match means abstention. Alternatives are
   not resolved by recency; gaps are not filled and `complete_sequence` is
   always `false`.
3. **Materialize only if needed.** Rebuild ties derived bytes to current source
   content, scope, identity, version and dimension, validates the selected
   writes together, and stores them in the same SQLite file. Missing or
   incompatible derived data is not new evidence: matching cache reads are
   validated, with request-local computation on a miss. Checksums detect
   corruption, not authenticated origin. See the [projection reference](engine-techniques.md#explicit-persistent-bsc-projection).
4. **Change or remove.** Fact and retention writes invalidate the corresponding
   native derived rows transactionally. Current eligibility can suppress a
   record at expiry without a write. Suppression is not physical erasure of
   projections, sources, audit history, or backups. A response already copied
   into a client is not rewritten by the database.

## Read further

- [Techniques and algorithms](engine-techniques.md) for commands, cache
  contracts, literal lookup and experimental maintenance details.
- [Memory atlas](brain-map.md) and [activity receipts](graph-activity.md) for
  the difference between geometry, returned ranks and observed events. None
  introspects private agent reasoning or hidden model state.
- Public source: [BSC primitives](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/holographic.py),
  [native scorer](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/native_hms.py),
  [configured retrieval](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/research.py),
  [text projections](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/bsc_projection.py),
  [role recall](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/bsc_association.py), and
  [step recall](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/bsc_sequence.py).
