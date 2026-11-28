# Techniques and algorithms

Palimpsest is a **transactional evidence store with bounded retrieval**, not an
LLM trained to remember. Its local SQLite records own identity, scope, revisions,
provenance, conflicts, consent, retention and audit state. Ranking scores never
create authority. This page describes code paths, not a claim that every
technique improves real task performance.

Start with [Holographic Memory and Binary Spatter Codes](holographic-memory.md)
for a runnable example and a route/persistence table. This page is the deeper
reference for retrieval, explicit projection maintenance, and evidence checks.

## 1. Know which path you are reading

| Entry point | Candidate source and ranker |
| --- | --- |
| `Store.search()` | Scoped FTS5/lexical and clause-support checks with bounded typed-entity evidence; no BSC scoring |
| Direct `Store.search_hybrid()` without policy overrides | Eligible `Store.search()` candidates, then native BSC text similarity + lexical + entity scores and bounded rehearsal signal |
| SQLite `Service.dispatch('search_hybrid', …)` in the usual configuration | `ResearchLayer.configured_hybrid_search()`; native BSC/lexical/entity fusion without an embedding provider/index. With both configured, a positive vector signal selects cosine ordering, with BSC breaking equal cosine scores. Failure or no positive vector signal preserves lexical order. |
| Policy-bearing public hybrid requests | Route to explicit policy implementations through `Store.search_hybrid()`/`Store.search()`; do not silently combine arbitrary policy, interval and vector paths |
| [OpenSearch authority](opensearch-memory-authority.md) `memory_search_hybrid` | Its own bounded lexical/vector/entity union and current-document checks, then BSC contributes directly to the fused ranking. Not the SQLite optional-vector route. |
| `context_packet` | Bounded serialization of eligible evidence and explicit retrieval attribution; not an independent memory authority |

Ordinary public SQLite hybrid requests use the same bounded native BSC scorer
as direct Store hybrid retrieval. `native_hms_version: native-hms-v1` and per-row
`native_hms_status: scored` attest actual scoring, with raw `bsc_similarity`
and `bsc_dimensions`. Health describes the executable contract, not whether a
particular request ran. `retrieval_method` retains the existing optional-vector
compatibility labels; `deterministic-fallback` does not mean BSC was bypassed.
Explicit policy/interval paths still do **not** silently opt into BSC ranking.

SQLite native scoring is all-or-nothing within 200 candidates, 4,096 characters per
query/document and 32,768 total characters. It never truncates evidence to fit:
`budget-exceeded` or `unavailable` preserves lexical order with no invented score.
Query and duplicate document vectors are computed once per call unless an
operator explicitly rebuilt a matching persistent projection. Ordinary reads
never populate or repair a projection. No automatic ingestion is introduced.

### Explicit persistent BSC projection

For an **existing local SQLite database** and already eligible, reviewed fact
identifiers, the operator can explicitly materialize up to 200 selected facts:

```bash
palimpsest-cli --db ./memory.sqlite3 bsc-rebuild FACT_ID [FACT_ID ...]
```

The corresponding authenticated Service/HTTP operation is
`bsc_rebuild` with `{"fact_ids": ["FACT_ID"]}`; MCP exposes
`memory_bsc_rebuild`. A read-only credential is refused. This is deterministic
rebuild, not capture, approval, an embedding-provider call or a production
backfill. Repeated calls explicitly rebuild; there is no request-ID receipt
replay interface. Public `search_hybrid` automatically reuses only exact matches
among candidates that ordinary authorization and retrieval policy admitted.
CLI `search` remains lexical. For native text hybrid evidence from an **existing
local database**, use the separate read-only command:

```bash
palimpsest-cli --db ./memory.sqlite3 search-hybrid "Cedar review" --limit 5
palimpsest-cli --db ./memory.sqlite3 search-hybrid "Cedar review" --prefetch
# Optional explicit historical instant:
palimpsest-cli --db ./memory.sqlite3 search-hybrid "Cedar review" --as-of 2026-11-04T00:00:00Z
```

`search-hybrid` returns the complete canonical read-only Service envelope,
including citations, abstention and per-result native scoring metadata. It uses
native Store hybrid retrieval, **not configured embedding-provider reranking**;
it does not initialize optional providers or migrate/rebuild the database.
`--limit` is 1..20 (default 5); `--prefetch` preserves prefetch exclusions and
`--as-of` preserves the existing historical eligibility rules. Existing CLI
`--namespace`/`--workspace` select trusted local filesystem scope; these flags
are not remote credentials or a replacement for HTTP/MCP authentication.
Unsupported provider/policy/interval flags are refused rather than ignored.
Absent databases are refused without creating their parent directory. Reads
leave database bytes unchanged and never capture, approve or repair evidence.

Executable disposable acceptance (no production database required):

```bash
PYTHONPATH=. python -m unittest tests.test_native_hybrid_cli -v
```

It exercises separate real CLI processes for explicit capture → pending review
→ explicit local approval → fresh cited native recall → correction → fresh
recall → forgetting, with no provenance repair after approval/correction. It
also checks complete canonical read-only Service equality, recall with a selected projection
present, prefetch/history, foreign workspace, unverified/unrelated evidence,
invalid bounds and missing-path refusal. The versioned three-pair synthetic
benchmark records fresh CLI startup plus retrieval separately from an already
constructed local Service. This demonstrates CLI availability and lifecycle
contracts, **not** model task-success gain, reliable tail/relay latency,
production activation or cached-client reconnection. Broader representative
native multi-session benefit remains unmeasured.

The optional `native_bsc_projection` table lives in the **same authoritative
local SQLite file**, but its vectors are derived, never evidence authority.
Identity binds native scoring version, dimensions, database identity,
namespace/workspace, fact ID, content SHA-256 and visibility/owner scope. A
vector checksum detects accidental payload corruption; it is **not** origin
authentication or an HMAC. Exact owned DDL/triggers are checked before use.
Absent or incompatible projection metadata, changed identities or corrupt bytes
cause bounded request-local recomputation; reads never write repairs. Explicit
rebuild refuses partial/incompatible projection schema. Existing core/Service
admission remains unchanged; projection DDL is created only by explicit rebuild.

Fact insert/update/delete and retention insert/update/delete invalidate selected
rows in the same SQLite transaction. Rebuild and its Service success audit roll
back together; nested source changes during encoding refuse. Before returning a
successful `projected` count, rebuild reads back the complete selected text-vector,
role-association and episode-step batches after all projection publication
callbacks and requires exact identifier, identity, vector bytes and checksum
equality. This final batch check also detects a later row discarding an earlier
row or sequence publication damaging an association already checked by its
publisher. A discarded or altered write refuses and rolls back all three
projection batches, including existing projections. This is transaction-local
acknowledgement, not a claim about future commits or physical storage durability.
After encoding,
rebuild rechecks the whole selected batch at one fresh clock instant before
publishing any projection rows or tables. A fact reaching its retention expiry
or validity cutoff during encoding refuses the whole batch; an existing
projection is left unchanged, not partially refreshed. This is a prepublication
check, not a guarantee that time cannot advance again before commit or later
retrieval. Current provenance, support, scope, lifecycle and temporal gates
still apply. Clock
expiry suppresses retrieval even without a write; this does **not** physically
erase a retained projection, source evidence, audit history or old backups.
There is no new sidecar/key: a SQLite backup includes the derived table and
triggers. A same-identity disposable restore reuses them; mismatched database or
fact identities cannot. This fixture does not certify release recovery or
reconcile deletions since an old backup.

### Explicit role-bound association recall

The **read-only** `bsc_association_recall` operation retrieves only eligible source
facts whose complete content has the explicit literal format
`subject | relation | value`. It does not infer triples from prose, silently
promote a capture candidate, or treat formatting as provenance. Normal reviewed
capture/approval or explicit provenance confirmation is still required first.
For example, on a disposable existing database, with a reviewed eligible fact
whose content is exactly `Cedar | owner | Mira`:

```bash
palimpsest-cli --db ./memory.sqlite3 bsc-association-recall Cedar owner --limit 5
# Service operation: bsc_association_recall; HTTP POST /v1/dispatch args:
# {"subject":"Cedar","relation":"owner","limit":5,"prefetch":false}
# MCP: memory_bsc_association_recall with the same arguments
PYTHONPATH=. python scripts/benchmark_bsc_association.py
```

The result includes the original fact ID and citation, source-content SHA-256,
literal `subject`, `relation`, `value`, and
`bsc_association_version: native-bsc-association-v1`. SHAKE atoms are domain-separated
by version and role; XOR binding/unbinding distinguishes subject/value reversal.
`bsc_value_similarity: 1.0` is the **mechanical exact binding round-trip**, not a
confidence, entailment, semantic relevance or trust score. Equality of the
literal roles, not approximate vector similarity, admits the value. Characters
and case are preserved; no synonym/case normalization is implied. Fields are
1–256 characters without pipes, controls or surrounding whitespace. Arbitrary
prose, malformed triples and unmatched roles do not become associations.

Function words in structured fields are still literal data: an explicitly
reviewed `A | is | Review backup` can be recalled with subject `A` and relation
`is`. When **both fields together have no substantive lexical tokens**, this
operation uses a private `bsc-literal-support-v1` token view through the same
Store candidate authorization, provenance/support, conflict, freshness and
citation pipeline. Complete case-sensitive role equality still determines the
returned value; reversal, case changes and a different relation do not match.
This does not enable stopword-only ordinary search or hybrid queries, infer
triples, widen scope, promote candidates, or relax evidence admission. Candidate
and result bounds remain unchanged and non-exhaustive. Existing nonempty-query
behavior and episode recall are unchanged. The disposable regression command
below includes actual capture → explicit review → a fresh authenticated HTTP
client's cited value selection → correction → forget, plus real stdio MCP,
read-only projection restart, expiry, rollback and private/prefetch controls:

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_literal_admission -v
```

This repairs a literal lookup contract demonstrated to fail before the change.
It is not a matched model-task gain, production activation, native Hermes prompt
handoff, or representative multi-session usefulness result.

The public operation and direct Store path share ordinary scoped lexical
retrieval, provenance, conflict/lifecycle/expiry and prefetch eligibility. An
initial snapshot and a final exact-content eligibility read prevent nested
lifecycle changes during binding from exposing the obsolete source. It returns
at most 32 results from a bounded 64-result lexical candidate window, always
`exhaustive: false`; no result does not prove global absence, nor does one result
prove uniqueness. Applicable alternatives are returned, never selected by
recency as an authority decision. Explicit unresolved-conflict admission remains
unchanged. No interval, historical or arbitrary policy-join arguments are
accepted by this operation. No provider is called or optional vector required.

Existing persistent source facts survive restart and ordinary supported SQLite
recovery. Association vectors default to **request-local** derivation. To persist
only explicitly selected, already eligible literal-role facts, use the same
`bsc-rebuild FACT_ID [FACT_ID ...]` command (Service/HTTP `bsc_rebuild`, MCP
`memory_bsc_rebuild`). Nonliteral eligible facts still receive only the text
projection. The existing `projected` response counts selected text projections,
not association rows. Repeat rebuild explicitly to populate associations after
an upgrade; selecting a backend or recalling a value never backfills.

The separate optional `native_bsa_projection` table contains role-bound and value
vectors, with association version, text-policy version, dimensions, database
identity, namespace/workspace, fact ID, exact content hash and visibility/owners.
Both projection tables and the Service success audit share one transaction;
source changes during role encoding refuse and roll back. Exact owned DDL and
all six source/retention triggers must match. Fact/retention insert, update and
delete invalidate the row transactionally; current clock expiry suppresses
recall but is **not physical erasure**. The projection cannot admit a source,
resolve a conflict or widen scope. Final authoritative exact-content eligibility
is rechecked even for cached bindings.

Missing/corrupt/mismatched projection rows fall back to bounded request-local
binding, preserving the full response/citations; reads do not repair them.
Explicit rebuild refuses partial/incompatible owned schemas. Payload SHA-256
checksums detect accidental corruption, not authenticated origin or hostile
SQLite rewrites. No new key/sidecar is needed: ordinary identity-bound SQLite
backup/restore includes both derived tables/triggers. Disposable restore and
foreign-database refusal are tested, not proof of release recovery or deletion
reconciliation against an old backup. `native_hms.persistent_vectors` continues
to describe the text projection schema, **not association population/parity**.

Run `PYTHONPATH=. python scripts/benchmark_bsc_association_projection.py` for the
versioned four-query synthetic public-response/atom-work comparison. It is not
learned semantic uplift, relay latency, reliable tail timing or a model-task
benefit study. Explicit literal episode steps are described below; matched
multi-session task benefit remains unmeasured. There is no new association approval operation or implicit
production ingestion/activation.
CLI recall requires an existing database and opens it read-only; absent paths
are not created. HTTP supports authenticated read-only credentials and refuses
scope widening. MCP exposes a read-only tool with canonical bounds. This does
not install a new tool into a running/cached Hermes provider or production.
The versioned four-case synthetic association preflight checks exact roles, citations,
unsupported-role abstention and forget suppression through Service; it is **not**
a matched model-task benefit study, a paraphrase benchmark or relay latency proof.

### Explicit persistent episode steps

For an already reviewed eligible source fact, use literal content such as
`Cedar | step:0 | Capture evidence`. `step:POSITION` is case-sensitive canonical
ASCII decimal, 0..255, with no leading zero except `0`. Episode/value fields
follow the same 1..256 literal-character rule as roles above. There is no prose
extraction, new approval operation or conversion of ordinary `episode` records.
A user-supplied position is explicit evidence, **not verified event chronology**.

```bash
palimpsest-cli --db ./memory.sqlite3 bsc-sequence-recall Cedar --limit 32
# Service/HTTP operation: bsc_sequence_recall
# args: {"episode":"Cedar","limit":32,"prefetch":false}
# MCP: memory_bsc_sequence_recall
palimpsest-cli --db ./memory.sqlite3 bsc-rebuild FACT_ID [FACT_ID ...]
PYTHONPATH=. python scripts/benchmark_bsc_sequence.py
```

Normal capture/review or explicit provenance confirmation must precede rebuild
or recall. Formatting alone does not admit a fact. `bsc_rebuild` accepts selected
eligible fact IDs, not an inferred whole episode, and `projected` still counts
selected **text rows**, not step/association rows. Repeat rebuild explicitly
after upgrading; neither a read nor backend selection populates missing rows.
CLI recall opens an existing database read-only and refuses absent paths without
creating directories. Authenticated read-only HTTP credentials may recall, not
rebuild; caller-selected scope is refused. MCP declares canonical bounds and a
read-only discoverable tool. A published tool does not reload cached clients.

The response preserves the ordinary source row/citation, literal `episode`,
integer `position`, `value`, exact `source_content_sha256`, and
`bsc_sequence_version: native-bsc-sequence-v1`. A version/role-separated episode
atom XOR-binds a circularly position-permuted value atom; inverse permutation
recovers that exact value vector. `bsc_value_similarity: 1.0` is a **mechanical
round-trip**, not confidence, semantic relevance or trust. This operation does
not use lossy whole-sequence bundling or approximate nearest-match admission.
SQLite source evidence, not vector similarity, supplies every returned value.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_sequence_key -v
```

The candidate window is at most 64 ordinary scoped lexical results; output is
at most 32, sorted by explicit position then source ID (not authority/recency).
`exhaustive: false` and `complete_sequence: false` always apply. Gaps are not
filled; `ambiguous_positions` identifies positions with distinct case-sensitive
literal **values within the admitted window**, before the display limit. Repeated
evidence for one identical value does not create ambiguity; all cited source rows
are preserved. Different values (including a case difference) remain alternatives,
not an automatically resolved conflict. No global
absence/uniqueness/completeness claim is possible. Normal unresolved-conflict,
provenance, privacy, scope, expiry and prefetch gates still apply. Historical or
interval query selectors are not accepted. A final authoritative exact-content
read suppresses source changes during derivation, including cached reads.

The optional local `native_bsq_projection` stores binding/value bytes plus exact
sequence/text-policy/dimension/database/fact/content/namespace/workspace/owner
identity and a SHA-256 payload checksum. Its table and all six source/retention
invalidation triggers must match reviewed DDL. Rebuild, text/association/step
publication and the Service success audit share one transaction. Source change
during encoding refuses and rolls back. Fact or retention insert/update/delete
invalidates transactionally; missing, corrupt or mismatched cache falls back
without read-time repair. Incompatible optional DDL refuses explicit rebuild.

Expiry by the current clock suppresses but does not physically erase retained
vectors or source/audit/backups. Checksums are not authenticated origin or a
defense against hostile coordinated SQLite rewrites. No separate key/sidecar is
introduced. Identity-bound SQLite backups include the optional table/triggers;
disposable restore/foreign-identity refusal are exercised, **not** coordinated
release recovery or reconciliation of deletions since an old snapshot. Health
`native_hms.persistent_vectors` still describes the text schema, not step counts
or projection parity.

The versioned five-record/three-query synthetic paired preflight checks complete
public-response equality, citations, positions, unsupported-episode abstention,
restart projection reuse and forgotten-step suppression. It measures avoided
value-atom computation and descriptive local Service time only: **not learned
sequence semantics, end-to-end relay latency, stable tails or matched actual
multi-session model-task benefit**. Production activation is a separate release
gate; no production ingestion, automatic approval or backfill is authorized.

### Python-client full hybrid evidence

Use `search_hybrid` when a later client needs typed abstention, citations, native
score metadata or the canonical prefetch/history selectors rather than just rows:

```python
packet = client.search_hybrid("Cedar review", limit=5, prefetch=True, as_of=None)
if packet["retrieval_status"] == "insufficient_evidence":
    print("No eligible evidence; do not infer an answer.")
for row in packet["results"]:
    print(row["content"], row["citation"]["fact_id"])
```

Here `client` is an authenticated `RemoteClient` or a `LocalClient` constructed
with the intended Service and principal. `OfflineClient` inherits the same local
read without queuing or synchronizing anything. The complete canonical response
is returned unchanged, including `as_of`; normal scope, privacy, provenance,
conflict, expiry and prefetch controls still apply. Scope is not a method argument.
History selectors do not resurrect forgotten or otherwise ineligible evidence.
Arguments are validated by the authoritative operation; failures remain errors.
The existing `search()` convenience method still returns a row list unchanged.
Local reads use the supplied Service's selected backend, while HTTP uses the
server configuration; the wrapper does not configure or activate a provider.
Existing explicit HTTP search-overload advice is preserved with **no automatic
retry**. Mutations, unknown transport outcomes and the offline outbox are unchanged.

Executable acceptance from a source checkout:

```bash
PYTHONPATH=. python -m unittest tests.test_native_hybrid_clients -v
```

### Python-client literal recall

`LocalClient`, `RemoteClient`, and inherited `OfflineClient` reads expose the
same explicit literal operations without calling a private transport helper:

```python
association = client.bsc_association_recall("Cedar", "owner", limit=5, prefetch=False)
sequence = client.bsc_sequence_recall("Cedar", limit=32, prefetch=False)
for row in association["results"]:
    print(row["value"], row["citation"]["fact_id"])
for row in sequence["results"]:
    print(row["position"], row["value"], row["citation"]["fact_id"])
```

Here `client` is an existing authenticated `RemoteClient`, or a `LocalClient`
constructed with the intended Service and principal. These methods return the
**complete canonical response**, unlike `client.search()`'s row list. Preserve
`exhaustive`, `complete_sequence`, `ambiguous_positions`, evidence-policy and
abstention metadata when presenting results. Limits and `prefetch` are validated
at the authoritative operation; no scope override is accepted. Local reads pass
the client principal; HTTP scope/identity remains server-derived from credentials.
No new capture/review/rebuild API, normalization, provider activation, caching or
automatic retry is introduced. Transport/authorization/validation failures remain
errors, not successful empty results. The existing HTTP read-overload advice also
covers these two native BSC reads: an exact bounded server 503 admission refusal
raises `RetryableReadOverload` (an `HTTPError` subclass) with `retry_safe=True`.
It means this read was not admitted, not that an empty evidence response was
returned. The client never retries automatically; the caller chooses whether to
make a later request. Other errors, unknown outcomes and all mutations—including
`bsc_rebuild`—retain their existing error contracts. Offline reads still require
the supplied local Service and
do not enqueue mutations or alter the outbox; they are not remote synchronization.

Run the complete executable synthetic example:

```bash
PYTHONPATH=. python -m scripts.benchmark_bsc_clients
```

It uses a disposable local database and explicitly reviewed synthetic sources,
rebuilds their projections, and exercises Local, Offline, and authenticated HTTP
recall against canonical responses and source hashes. The focused contract tests
do not establish Hermes multi-chat task benefit, relay latency, deployed-client
reconnection, or production activation. Consent, provenance, visibility, expiry,
and conflict gates remain unchanged.

## 2. Understand native BSC / HDC / VSA

![BSC operations: SHAKE-256 symbol encoding, XOR binding/unbinding, lossy majority bundling and normalized Hamming comparison; bounded text scoring is wired into public hybrid retrieval.](assets/diagrams/bsc.svg)

[Open diagram at full size](assets/diagrams/bsc.svg) · The steps and boundaries are explained in the text below.

`palimpsest/holographic.py` implements Binary Spatter Codes (BSC), a binary form
of hyperdimensional computing / vector-symbolic architecture:

- **Atoms:** SHAKE-256 deterministically expands a case-sensitive UTF-8 symbol
  into an 8,192-bit code by default (1,024 packed bytes). These are pseudorandom
  codes, **not learned embeddings**. Word, trigram, and versioned literal roles
  occupy separate symbol domains.
- **Binding:** bitwise XOR. Unbinding with the same key recovers the bound vector
  exactly (`(a XOR b) XOR b == a`). XOR alone is commutative; it does not encode
  subject/object order unless distinct roles or positions are supplied.
- **Bundling:** bitwise majority vote; repeated inputs count repeatedly. Even
  ties use deterministic content-derived tie bits. Bundling is lossy and is not
  associative; it is not an exact replacement for storing the source assertions.
- **Similarity:** bipolar Hamming similarity is `1 - 2 * popcount(a XOR b) / d`
  for bit dimension `d`. Independent pseudorandom atoms center near zero. The
  atlas uses normalized distance `popcount(a XOR b) / d` for placement instead.
- **Text encoding:** lowercased alphanumeric words plus character trigrams are
  bundled under `word:` and `trigram:` symbols. Trigrams are taken from the
  space-padded, normalized whole string; repeated occurrences still vote.
  Shared surface forms can produce a signal; synonyms and paraphrases have no
  general recall guarantee. This scorer does not bind, rotate, or decode records.
- **Associative experiments:** `HolographicIndex.associate/recall` binds explicit
  subject/relation/value atoms and compares unbound values to supplied candidates.
  This is not automatic factual extraction or open-ended answer generation.
- **Sequence experiments:** circular bit permutation tags positions before
  bundling. `permute/unpermute` are invertible, while the final bundle is lossy.
- **Cleanup experiments:** an implicit Sylvester-Hadamard codebook and fast
  Walsh-Hadamard transform score codewords without materializing the full matrix.
  Cleanup is against that explicit codebook, not a semantic language model.

**Wired versus available:** Store and public hybrid retrieval share native
`native_hms.score_candidates()` (text encoding and similarity). Dedicated explicit
role and episode-step operations above expose scoped literal evidence with optional
persistence. The general `HolographicIndex`, lossy `encode_sequence` and Hadamard
cleanup utilities are not default public retrieval, a learned associative corpus
or a persistent compressed authoritative database.

Direct Store scoring normalizes lexical score by the candidate-batch maximum
and maps bipolar BSC similarity to `[0, 1]`. It weights lexical, BSC and entity
scores at `0.50`, `0.35` and `0.15`, then weights the result at `0.95` with `0.05`
for rehearsal (`min(count / 10, 1)`). No eligible evidence means abstention, not
a zero-confidence guess. These are ranking heuristics, not probabilities or
evidence of improved task completion. The [atlas](brain-map.md) shows returned
ranks separately from projected code distances; [activity receipts](graph-activity.md)
observe selected boundaries, not ranking traversal or hidden agent reasoning.

## 3. Put the other mechanisms in context

- **Evidence eligibility:** principal-derived namespace/workspace, visibility,
  provenance, temporal applicability, deletion and unresolved-conflict rules,
  query support and retention constrain candidates before optional ranking.
- **Bounded relationships:** explicit typed entity/edge evidence and bounded
  traversal can connect claims; shared names do not establish arbitrary predicates.
- **Corrections:** prior revisions remain linked to successors with immutable
  correction-event content hashes. Newer timestamps alone do not select truth.
- **Explicit expansion:** reviewed finite aliases, including opt-in ticket
  `next action`/`next_action` equivalence, are not broad semantic paraphrasing or
  global identifier normalization. Literal/path/context refusal rules remain.
- **Embeddings:** explicitly configured provider vectors are derived, identified
  by model/dimension/content/scope/revision and checked for compatibility. No
  positive signal or provider failure preserves a deterministic fallback.
  Retrieval does not authorize automatic production backfill.
- **Trust/rehearsal:** explicit cited feedback and event counts are stored;
  unknown trust is not a positive confidence measurement. Feedback does not
  bypass scope/provenance constraints.
- **Code evidence:** Python AST and optional tree-sitter indexing produce
  revision/path/line/hash-grounded snippets, not whole-program correctness proof.
- **Audit/recovery:** operation-specific replay, signed checkpoints where
  configured, schema admission and identity-bound restore provide bounded
  integrity evidence. NFS is not suitable for live SQLite storage.

## 4. Separate implementation from demonstrated benefit

Tests establish algebraic/contract behavior and selected integration paths.
They do not show that BSC is better than lexical retrieval, that the engine
outperforms good handoff summaries, or that all external vendor services have
passed live acceptance. Preserve failed-first studies and distinguish a focused
pass, canonical suite, actual deployment, and representative workflow outcome.

Source anchors: `palimpsest/holographic.py`, `store.py::search/search_hybrid`,
`service.py::_dispatch`, `research.py::configured_hybrid_search/hybrid_search`,
`tests/test_holographic.py`, `test_holographic2.py`, `test_hybrid_memory.py` and
`test_typed_abstention.py`. See [retrieval](retrieval.md),
[architecture](architecture.md) and [evaluation](evaluation.md).

<div class="pm-next" markdown>
[← Follow a query](retrieval.md) [What has been measured →](evidence.md) [Backend configuration](backends.md)
</div>

### Python-client acceptance boundary

The BSC client workflow above is verified with an authenticated disposable HTTP
listener, not by enabling a production projection or reconnecting a cached Hermes
client. Required PR discovery also retains the real CLI listener's authenticated
200 and unauthenticated 401 controls. Its readiness check gives startup and the
first authenticated response one shared **five-second** monotonic allowance,
rather than imposing a separate one-second response deadline. A controlled real
CLI response delayed 1.2 seconds succeeds within that allowance; a six-second
response still times out, is not retried, and the fixture child is terminated and
reaped. This is test-fixture budget consistency, not a production latency gain or
proof of the cause of an earlier hosted timeout. Production HTTP behavior,
security, request deadlines and all required release gates are unchanged.

### Native BSC read admission and recovery

A later-session association or episode read can encounter a saturated HTTP read
lane even when its evidence is eligible. Both Python `RemoteClient` methods now
recognize only the existing exact bounded `503` / `overloaded` / `request not
admitted` response. This does not infer retry safety from any arbitrary 503 or
from a transport failure, expose queue contents, retry reads automatically, or
retry projection writes. Authentication failures remain original 401/403 errors.
Successful responses—including source citations and ambiguity metadata—are unchanged.

```python
from palimpsest.read_overload import RetryableReadOverload

try:
    packet = client.bsc_association_recall("Cedar", "next action")
except RetryableReadOverload:
    # No request was admitted. Surface busy status; a later read is a caller choice.
    packet = None
```

### Bounded literal-association ambiguity

`bsc_association_recall` (including the Python clients and MCP
`memory_bsc_association_recall`) reports `observed_value_count` and
`value_ambiguity`: `observed_multiple` or `not_observed`. Counts use distinct,
case-sensitive literal **values** among fully admitted candidates after the
final lifecycle readback, **before** applying the requested result limit.
Thus a one-row response can still report multiple observed values. A consumer
must review competing evidence rather than select an action from that first
row. These fields do not resolve a conflict or claim that multiple values are
necessarily incompatible. Repeated evidence for one identical value counts once.

For example, two explicitly reviewed facts `Cedar | next action | Review backup`
and `Cedar | next action | Review restore` produce
`observed_value_count: 2` and `value_ambiguity: observed_multiple` even with
`client.bsc_association_recall("Cedar", "next action", limit=1)`.
Both facts must first pass the existing capture/review and scoped evidence gates.

### Episode agreement after explicit correction

Two reviewed source rows at `Cedar | step:1` can agree after an explicit
correction. `ambiguous_positions` now observes distinct literal values, not row
count: two cited `Review backup` rows produce `[]`, while `Review backup` and
`Review restore` produce `[1]`, even with a one-row display limit. No source row
is collapsed and no winner is selected. `[]` means no competing values were
observed in the admitted window, **not uniqueness or sequence completeness**.
Current scope/provenance/lifecycle and final exact-content readback still apply.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_sequence_ambiguity -v
```

### Lossless native tool-result JSON

The Hermes provider omits optional JSON separator whitespace in framed tool
results, including literal association and episode recall. It preserves **every
decoded field**, source citation, revision/content hash, literal space inside
strings, ambiguity/non-exhaustiveness flag and untrusted-data policy. Existing
Unicode/control and `<>&` escaping remains intact. This is serialization
compaction, not a lossy summary, a new recall policy or learned compression.
Prefetch string framing is unchanged. The separately byte-budgeted
`memory_context_packet` response retains its server-owned serializer and bypass;
this change does not redefine that budget or bound outer protocol envelopes.
No runtime installation or restart is implied by source availability.

```bash
PYTHONPATH=. python -m unittest tests.test_hermes_compact_results -v
```

The executable disposable test initializes authenticated MCP, lists tools,
captures a pending source, explicitly reviews it, then uses fresh provider
sessions to read cited evidence, an explicit correction and forget suppression.
Each response is compared with the complete canonical payload before checking
compact bytes. Neighboring regressions retain scope/auth/private/expired-source
and native Chat/Responses handoff boundaries. No production approval occurs.

### Native MCP read overload is not empty recall

For tools in the generated native provider's explicit read-only evaluation
allowlist (including hybrid search, health, role-bound BSC association and
sequence recall), an **exact HTTP 503 admission refusal** now returns:

```json
{"error":{"code":"overloaded","message":"read not admitted; caller may retry","retry_safe":true}}
```

The caller can decide whether to try a new read later; the provider does not
automatically retry this refusal. It preserves its connection readiness and
never substitutes an empty memory result. After capacity is released, the same
read returns its complete cited evidence unchanged. This advice certifies only
the recognized pre-dispatch admission refusal, not generic HTTP 503, a tool-level
error, semantic absence or service health. Unknown/malformed/duplicate-key,
oversize or error-body-read failures retain conservative unavailable handling.
The body inspection is capped at 257 bytes (256 plus one overflow byte), and
all inspected HTTP errors close. Writes, initialization, unknown operations,
authentication failures and tools outside that explicit allowlist (including
`memory_context_packet`) do not receive this new advice. No write is replayed.

```bash
PYTHONPATH=. python -m unittest tests.test_hermes_read_overload -v
```

### Opt-in bounded FIFO MCP read waiting

Both stdio and authenticated MCP HTTP support a startup-only read queue:

```bash
PALIMPSEST_MCP_EXECUTION_READ_QUEUE=8 \
PALIMPSEST_MCP_EXECUTION_READ_QUEUE_TIMEOUT_MS=1000 \
python -m adapters.palimpsest_mcp --db ./memory.sqlite3
```

`READ_QUEUE` defaults to **0** (the existing immediate refusal), accepts strict
integers 0–256, and counts **waiting** canonical synchronous reads across tools,
not active workers. `READ_QUEUE_TIMEOUT_MS` defaults to 1000 and accepts 1–30000;
it is one total admission-wait budget, not a tool-execution timeout. Invalid
settings fail before opening a database and never echo supplied values. Values
are snapshotted at server construction; changing environment does not resize a
running server. The same variables apply to `adapters.palimpsest_mcp_http`.

When enabled, eligible reads—including literal BSC association/sequence recall—
wait FIFO within this server's read lane. Waiting uses asynchronous events, not
additional waiting worker threads or reserved shared/read worker slots. The
existing shared/read quotas still bound actual workers; opposite-lane writes can
progress when shared capacity remains. Overflow, wait expiry or a shutdown
fence returns the content-free `read not admitted; caller may retry; no tool
invocation` refusal before the canonical read starts. This MCP tool error advises
that a later read is safe; it is distinct from the HTTP-503 retry-advice envelope.
The caller chooses any later request; the server performs no automatic retry.
Cancelled or expired waiting reads never invoke later. Cancelling an active
synchronous call still holds its occupancy until that worker actually finishes.
Writes and unknown tools retain the generic `execution not admitted; no tool
invocation` refusal.

Writes remain nonqueued unless the separate write queue below is enabled.
Unknown custom tools and asynchronous tools retain nonqueued behavior; read-only annotations cannot relabel a canonical mutation.
HTTP admission/body limits remain outer ceilings and may refuse before this
queue. FIFO is read-admission order, not completion order with multiple workers,
per-principal fairness, fairness against writes, an aggregate process-wide limit,
or graceful drain. Authentication/authorization is rechecked in the operation
worker; credentials do not gain authority by waiting. No queue contents are
exposed. A failed shutdown notification cannot change a completed tool result;
a stranded waiter remains bounded by its original deadline.

```bash
PYTHONPATH=. python -m unittest tests.test_mcp_read_queue -v
```

### Opt-in bounded FIFO MCP write waiting

Both MCP transports also accept startup-only
`PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE=0..256` (default **0**) and
`PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE_TIMEOUT_MS=1..30000` (default **1000**).
For example, prefix the stdio command above with
`PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE=4`. Invalid settings refuse before SQLite
creation without echoing values; the server snapshots settings at construction.

Only canonical synchronous mutations can join this separate FIFO queue.
Caller-facing read-only annotations do not change classification. Waiting
occupies no worker thread or shared/write slot. Overflow and wait expiry return
`execution not admitted; no tool invocation`; they never schedule a late write.
Cancellation before invocation removes the pending write; cancelling an active
worker does **not** prove rollback and retains occupancy until actual completion.
No automatic retry occurs. Preserve request IDs and the existing uncertain-write
contract rather than interpreting a missing response as nonexecution.

Read and write completions notify both queues because shared capacity can free
in either lane. Opposite-lane reads can progress with spare shared capacity.
Authentication and authorization remain operation-time checks; no queue contents
are exposed. FIFO is admission order within one lane, **not** per-principal or
cross-lane fairness, completion order, aggregate process limits or graceful drain.
Outer HTTP admission limits can still refuse before a tool reaches either queue.

```bash
PYTHONPATH=. python -m unittest tests.test_mcp_write_queue -v
```

### Terminal MCP queue admission fence (embedding hosts)

An embedding host owning a `StrictFastMCP` instance can call
`server.begin_execution_drain()` before retiring that instance. This is terminal
and idempotent: pending and new **canonical synchronous** reads receive
`read not admitted; caller may retry; no tool invocation`; writes receive
`execution not admitted; no tool invocation`. All pending waiters are notified,
not just the lane head. An admitted call that has not passed the worker
invocation fence is also refused. Waiting consumes no extra worker thread.

Already-started workers retain occupancy until their actual completion and may
still commit. Drain is **not** rollback, forced worker termination, a safe-write
retry signal for an earlier active call, or a complete bounded graceful-shutdown
protocol. Do not reopen a drained instance; construct a fresh server. Unknown
custom and asynchronous tools keep their existing behavior and are outside this
canonical synchronous fence. This adds no network-accessible admin operation.

Embedding hosts can opt into the same fence on HTTP lifespan exit:

```python
from adapters.palimpsest_mcp import StrictFastMCP

server = StrictFastMCP("owned-memory-server")
# Register the host's tools and retain its existing authentication middleware.
app = server.streamable_http_app(drain_on_exit=True)
# Or, before retiring a running instance:
# server.begin_execution_drain()
```

The default factory and standard CLI transports do **not** enable terminal drain
on ordinary app teardown: embedded callers may reuse the tool registry, while
FastMCP's individual HTTP session manager still has its own one-use lifecycle.
The example does not replace required credential middleware. This slice does not
add CLI shutdown orchestration, an active-worker wait deadline, process-wide
ceilings or principal/cross-lane fairness.

```bash
PYTHONPATH=. python -m unittest tests.test_mcp_queue_drain -v
```

### Bounded BSC result counts and display omissions

Both `bsc_sequence_recall` and `bsc_association_recall` return
`observed_result_count` and `omitted_result_count`. These count eligible **source
rows in the bounded candidate window**, after final lifecycle readmission and
before the display limit. The latter is `max(0, observed_result_count - limit)`;
the returned row count is their difference. Two alternative values at one
position are two evidence rows, not two observed positions. A caller can now
explicitly say “one displayed, one additional admitted evidence row omitted”
instead of confusing a limit-one result with the entire observed evidence.

For two reviewed `Cedar | step:1 | ...` alternatives, either recall at `limit=1`
reports observed **2**, omitted **1**, while retaining the existing ambiguity
metadata and the displayed row's citation. After forgetting one source, a fresh
recall reports observed **1**, omitted **0**. Pending, excluded, expired, foreign
or late-forgotten rows do not inflate either count. No additional content or IDs
from omitted rows are returned by these two fields.

```python
packet = client.bsc_sequence_recall("Cedar", limit=1)
print(packet["observed_result_count"], packet["omitted_result_count"])
# 2 1 for the two separately reviewed alternatives above.
```

These are **not corpus totals, pagination cursors, uniqueness certificates or
completeness guarantees**. At most 64 candidate rows are inspected; authorized
sources outside that window remain uncounted. Zero omissions means only that
the admitted window fits the display limit. `exhaustive=false` and the sequence
`complete_sequence=false` remain unchanged. Selection, ranking, scope, source
admission, projection invalidation and read-only behavior are unchanged.

### Observed episode interior gaps

Literal episode recall returns `observed_positions` (sorted unique positions)
and `missing_interior_positions` (absent positions strictly between the lowest
and highest observed positions). For reviewed `Cedar | step:1 | Review backup`
and `Cedar | step:3 | Review restore`, a call with `limit=1` still reports
`observed_positions: [1, 3]` and `missing_interior_positions: [2]`. A caller can
surface that gap for review rather than silently present a contiguous procedure.
No action is inferred for the missing position.

These fields use fully admitted source rows after the final lifecycle readback,
**before display truncation**, preserving all existing citations and competing
values. They describe the bounded candidate window, not the entire collection:
an absent source may be unrecorded, excluded, expired, outside the 64-candidate
window or no longer authorized. Empty and single-position evidence have no
interior gap; that does not prove the beginning/end or completeness. Both
`exhaustive` and `complete_sequence` remain false. Explicit zero-based positions
are supported, but no starting convention, chronology, winner or dependency is
guessed. No new read-time writes or production capture/approval is introduced.

```python
packet = client.bsc_sequence_recall("Cedar", limit=1)
print(packet["observed_positions"], packet["missing_interior_positions"])
# [1, 3] [2] for the two explicitly reviewed example sources above.
```

### Bounded reads of malformed BSC projections

Native text, role-association and episode-sequence caches reject malformed
persisted payloads **inside the SQLite selection**, before sqlite3 decodes the
payload into Python. Selection requires the exact current source identity,
BLOB vectors of the configured dimension and a 64-byte text checksum. The SQL
guard measures checksum bytes so a NUL character cannot hide an oversized
suffix from SQLite's text-length function. Existing
checksum verification still runs afterward. Invalid, foreign, incorrectly typed
or oversized derived rows fall back to deterministic encoding of the already
admitted source; no read-time repair, schema change or source-policy waiver is
introduced. Valid projections remain usable after read-only restart.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_projection_read_bounds -v
```

### Resume from an explicit episode position

`bsc_sequence_recall` accepts optional `from_position` (strict integer 0..255,
 default 0). Select only literal episode positions **at or after** that boundary
before display truncation. Counts, observed/interior-gap and ambiguity fields
refer to the selected, finally re-admitted evidence. It does not mark work done,
choose among alternatives, infer a next action, or certify completeness.

```bash
python -m palimpsest.cli --db /path/to/existing-memory.db bsc-sequence-recall Cedar --from-position 3 --limit 1
```

Python `LocalClient`/`RemoteClient.bsc_sequence_recall("Cedar", from_position=3)`
and MCP/Hermes `memory_bsc_sequence_recall` expose the same option. HTTP uses the
canonical `bsc_sequence_recall` operation. Source citations, consent/provenance,
scope, expiry and forget checks remain authoritative. A late forget removes the
selected source before return; a read-only restart can use rebuilt projections.

Selection operates **within the existing 64-candidate admission window**, not
before global candidate discovery. An empty selection cannot prove that later
positions do not exist elsewhere. `exhaustive=false` and `complete_sequence=false`
remain unchanged; this is not exhaustive pagination or a durable resume cursor.
Omitting the option (or using zero) preserves the existing decoded packet.

### Selected episode projection work

Episode recall applies the exact literal episode and `from_position` selection
**before looking up derived sequence projections**. Excluded prefix, malformed
and wrong-case source rows no longer cause sequence-cache payload decoding. An
empty selection does not open the projection lookup. This narrows work only;
the same authorized 64-candidate window is discovered first, the display limit
is applied afterward, and final source eligibility is still rechecked. Missing
or corrupt selected projections retain deterministic request-local fallback.
No schema, public arguments, ranking, evidence or read-time writes change.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_sequence_selection -v
```

### Selected association projection work

Literal association recall filters exact subject/relation and valid fields
**before looking up derived role-bound projections**. It still discovers the
same authorized, bounded 64-candidate window first. Only fully matching sources
enter cache lookup; an empty literal selection skips lookup entirely. Display
limits remain later, so omitted evidence and observed competing values are not
hidden. Final source/lifecycle readmission, citations, fallback encoding and
read-only state are unchanged. This is not a new ranker or broader retrieval.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_association_selection -v
```

### Final BSC rebuild expiry admission

An explicit `bsc_rebuild` checks the whole source batch again after projection
publication and readback, immediately before acknowledging it. Evidence can
expire while those writes run even if encoding finished before its deadline.
A source at its expiry boundary refuses the **whole** rebuild; newly created
projection tables and replacement rows roll back together. Existing warm caches
are preserved on refusal. Source-authorized recall still independently checks
current eligibility and never treats a cached vector as evidence authority.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_publication_expiry -v
```

### Request-local BSC association value reuse

`bsc_association_recall` now encodes each distinct fallback literal value once
per request, even when several admitted source rows repeat that value. Every
source remains a separate evidence row with its original citation. Display
counts, competing values, exact case/roles and final lifecycle readmission are
unchanged. Persisted projections retain their own validated payloads; no cached
row supplies authority for another row. Reuse is request-local, bounded by the
existing 64-source window, and performs no read-time writes or provider calls.

Use the unchanged CLI, authenticated HTTP, MCP or Hermes operation. For example:

```bash
python -m palimpsest.cli --db /path/to/existing-memory.db bsc-association-recall Cedar "next action"
PYTHONPATH=. python -m unittest tests.test_bsc_association_value_reuse -v
```

### Request-local episode fallback encoding reuse

`bsc_sequence_recall` shares each distinct deterministic fallback value atom
and one episode atom within the current authorized request. Different positions
still receive their own permutation/binding, and every source keeps its original
citation. Literal case, gaps, ambiguity, display counts, `from_position`, the
64-source admission bound and final lifecycle readmission remain unchanged.
Persisted payloads retain independent validation; no source lends cache authority
to another. No cross-request cache, schema/provider or read-time write is added.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_sequence_value_reuse -v
```

### Algebraic consistency of cached BSC bindings

A valid payload checksum does not prove that a stored association binding belongs
to the requested subject/relation, or that an episode binding belongs to its
literal episode/position. Recall now checks that unbinding recovers the cached
value vector exactly. If not, it deterministically re-encodes the admitted source
value and performs the normal binding/unbinding path; it does not return an
incorrect similarity or repair the persisted cache during a read.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_binding_consistency -v
```

This is an algebraic consistency check, **not cryptographic cache authenticity**
or proof that an arbitrarily coordinated binding/value pair encodes the claimed
source value. SQLite source authorization, scope, provenance and final lifecycle
readmission remain authoritative. No new ranker, schema, read-time write, provider
call or production activation is introduced. Synthetic integrity evidence is not
representative human multi-session task benefit or release/deployment acceptance.

### Empty literal association admission avoids encoding

If the authorized 64-source window contains no valid exact subject/relation
match, `bsc_association_recall` returns its existing `insufficient_evidence` /
`no_eligible_literal_association` packet without constructing BSC role atoms.
This includes absent sources, lexical matches with different literal roles and
sources excluded by scope, provenance or forgetting. No global absence or
completeness is inferred; `exhaustive=false` remains unchanged. Positive recall
still performs the normal binding/unbinding and final lifecycle admission; an
encoder failure is not disguised as a successful positive result.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_association_empty -v
```

### Final BSC rebuild admission cannot invalidate certified writes

`bsc_rebuild` repeats exact text/association/sequence projection readback after
its final clock and eligibility check. An owned synchronous clock/lifecycle
callback can otherwise mutate source state or invalidate derived rows after an
earlier successful readback. Such a rebuild now refuses instead of acknowledging
rows that SQLite no longer retains, and the complete transaction rolls back.
The existing expiry sample still follows the first complete readback; no expiry,
source admission, scope or authorization check is removed or moved earlier.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_final_rebuild_readback -v
```

This deliberately adds bounded SELECT work to an explicit rebuild, not ordinary
recall or read-time cache repair. It is not a latency improvement, a distributed
lock, physical erasure, power-loss proof or representative human multi-session
task gain. Source-authorized reads still enforce expiry after the final sampled
instant. Verified source is not production installation, activation or release.

### Experimental projection queries require exact vector identity

The experimental `bsc_query_association` and `bsc_query_sequence` operations
query explicitly written `bsc_projections`, **not** the source-authorized
`bsc_association_recall` / `bsc_sequence_recall` paths above. Association selection
requires exact subject, relation, optional role and dimensions. Omitting `role`
selects only role-less rows; it is not a wildcard. Sequence selection also
requires the stored dimensions to equal the requested dimensions. Both retain
namespace/workspace, active-status and expiry filtering. Incompatible vectors
are excluded before similarity computation, avoiding noise or dimension errors.
An association query without a matching projection returns `[]`; it no longer
assigns accidental scores to caller-supplied candidates without stored evidence.

```python
# Use an isolated local or authenticated remote client.
client.bsc_put_association("Cedar", "owner", "Mira", role="primary", dimensions=256)
client.bsc_query_association("Cedar", "owner", ["Mira"], role="primary", dimensions=256)
# [("Mira", 1.0)] locally; JSON transports return [["Mira", 1.0]].
client.bsc_query_association("Cedar", "owner", ["Mira"], role="secondary", dimensions=256)
# [] -- a different role is not approximate evidence.
```

These experimental scores are mechanical BSC similarity, not confidence or
citations. Exact vector identity alone does **not** establish source-linked memory
authority. The additional read-admission boundary below narrows linked reads;
it does not certify lifecycle invalidation/recovery, mutation replay or safe
whole-store rebuild for this separate experimental table. Prefer the reviewed,
source-authorized `bsc_*_recall` paths for agent memory. No automatic ingestion,
production activation, migration or deployment is performed by this change.

### Experimental linked projections honor source read admission

When an experimental projection names `memory_id`, both query operations now
require that source to pass the existing namespace/workspace, principal visibility,
knowledge-source access, temporal/retention, category, preference, canary,
support, provenance, stale-state and conflict gates. Missing or foreign links do
not become standalone synthetic projections. Admission runs before scoring and
again before returning results, so a synchronous scoring callback that forgets
a source cannot publish that source's earlier score or sequence. This is
request/snapshot admission, not distributed locking or a guarantee against a
commit after the final read.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_source_admission -v
```

A permitted source link is **not proof that projection fields are stated or
entailed by that source**. The exact-content snapshot boundary below additionally
binds the linked source version, not the meaning of arbitrary caller-supplied
projection fields. Standalone `memory_id=None` projections remain explicitly
synthetic; no source authority is implied. Reads never write or backfill. The
experimental table's narrow mutation replay is documented below. Complete
safe rebuild/recovery, physical erasure
and full lifecycle invalidation remain separate unmet criteria. Use the reviewed
source-authorized `bsc_*_recall` operations for agent-memory evidence. Source
acceptance is not deployment or representative multi-session task benefit.

### Experimental BSC MCP result envelopes

`memory_bsc_query_association` and `memory_bsc_query_sequence` return one JSON
object in both MCP `structuredContent` and the single compatibility text block:

```json
{"results": [["Mira", 1.0], ["Other", -0.0234375]]}
```

Association results preserve each candidate/score pair and its ordering; scores
are mechanical similarity, **not confidence**. Sequence `results` is a list of
complete row objects retaining `id`, `score`, `items`, `memory_id` and
`created_at`. Zero matches return `{"results": []}`, not an absent text block.
The advertised output schema describes an object with list-valued fields;
regressions pin the exact `results` key and nested pairs/rows. Invalid input and
scope-forging arguments remain tool errors, not empty successful results.

This intentionally replaces the experimental tools' former flattened MCP text
blocks. MCP consumers should decode `structuredContent["results"]` or parse
`content[0].text` as JSON and read `results`; do not pair adjacent text blocks.
Store, Service, LocalClient and HTTP query responses remain lists, and the
source-authorized `bsc_*_recall` envelopes are unchanged. The adapter only wraps
an already-admitted result; it performs no new retrieval, writes or retries.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_mcp_envelope tests.test_bsc_source_admission -v
```

### Experimental linked projection source snapshots

Explicit `bsc_put_association` and `bsc_put_sequence` writes now persist the
linked source's exact UTF-8 content SHA-256 with the projection ID, source ID,
database identity and namespace/workspace. The optional local
`bsc_source_bindings_v1` table is created only by an explicit producer for an
existing same-scope source; no ordinary read or standalone synthetic write
creates it. Binding and projection writes share one SQLite transaction. A
producer reads back its binding before returning; a discarded binding refuses
and rolls back rather than acknowledging an unusable new projection.

Both experimental queries require the exact saved binding **and** all existing
source read-admission checks before scoring and again before publication.
Changing source content without losing ordinary eligibility suppresses the old
projection, including a synchronous change during scoring. A correction to a
new revision does not retarget an existing projection. Invalidation/recovery
cannot silently rebind an old row. Reads never adopt or repair missing bindings.

**Compatibility:** pre-upgrade linked projections have no trustworthy original
snapshot and are withheld, even if their source is currently eligible. Explicitly
review the current source and recreate the desired projection through the same
put operation. Do not treat `bsc_recover_projections` or the experimental
whole-store rebuild as an adoption/migration path. Standalone `memory_id=None`
rows keep their synthetic behavior; missing/foreign source links remain denied.
Current readers refuse an incompatible owned binding-table layout without repair.
Earlier binaries do not implement this new experimental-query boundary: do not
use an older reader as a security-equivalent rollback merely because it can open
the file. Source acceptance does not authorize production migration or cutover.

```python
# Existing, explicitly reviewed source in the client's authenticated scope:
client.bsc_put_association("Cedar", "owner", "Mira", memory_id=reviewed_id, dimensions=256)
client.bsc_query_association("Cedar", "owner", ["Mira"], dimensions=256)
# Exact binding plus current admission is required; similarity is not confidence.
```

The hash is an exact-content integrity/version comparison, **not authenticated
origin, entailment, vector-payload attestation or evidence that arbitrary
projection fields appear in the source**. The table stores IDs/hashes, not copied
source text, and adds no secret sidecar. A disposable same-identity SQLite backup
and read-only restore retain bindings; that fixture is not the protected release
recovery drill or proof of deletion reconciliation. Withholding does not erase
retained projections/bindings, source evidence, audit history or old backups.
Narrow mutation replay and owned-binding cleanup are documented below. Full
experimental cleanup, safe rebuild/recovery and representative
multi-session task benefit remain separate requirements. Prefer reviewed,
source-authorized `bsc_*_recall` for cited agent memory.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_source_binding tests.test_bsc_source_admission -v
```

### Experimental rebuild retries retain the original result

Explicit `bsc_rebuild_projections(request_id="maintenance-unique-id")` uses one
actor-, operation- and server namespace/workspace-bound receipt for direct Store,
LocalClient, authenticated HTTP and stdio MCP. Reusing that key returns the
original `rebuilt_count`/`active_count`: it does not rebuild newly added or changed
sources, update earlier document vectors, or purge later eligible projections
and their source bindings. Counts are historical, not current eligibility or
physical-erasure evidence. Use a new key for a new maintenance request; omitted
or null `request_id` executes independent maintenance.

The existing optional `scope` string is a compatibility hint, **not a selector
or authorization boundary**. Maintenance still covers the server-selected
namespace/workspace. Its exact value is bound to the receipt; omitted and null
are equivalent. Changed hints, actors, Store scopes or operations conflict with
the old key (authenticated HTTP 409) without applying maintenance.

Public success audit, request receipt, purge/binding retirement and final
kind-safe document writes share a transaction. Audit/receipt append-then-fail
and outer rollback restore them together; retries after restart retain the
original result. A direct Store receipt does not gain a retroactive public
success audit. Existing source admission and association/sequence semantics
remain unchanged; this does not complete experimental recovery/retention or
establish representative task benefit.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_rebuild_replay -v
```

### Experimental rebuild is document-kind safe and transactional

`bsc_rebuild_projections` is an explicit whole-scope maintenance operation for
experimental document projections, not the source-authorized `bsc_rebuild` or
an experimental association/sequence producer. For each active memory in the
server-derived namespace/workspace it refreshes one version-1, 8192-dimensional
`document` projection (lowest ID if multiple compatible rows already exist),
or creates a missing compatible document. It never overwrites an association,
sequence, different-dimensional document or unsupported-version document with
text encoding. It does not reinterpret or adopt their source bindings.

```python
# Isolated LocalClient or authenticated RemoteClient; explicit maintenance:
result = client.bsc_rebuild_projections()
# {"rebuilt_count": <documents refreshed/created>, "active_count": <active sources>}
# Existing association/sequence queries retain their complete prior results.
```

The existing same-scope expired/invalidated projection purge now shares the
rebuild transaction. Encoding, persistence or final batch-readback refusal rolls
back both purge and partial document writes. Acknowledgement requires each
selected document's exact scope, source ID, kind, version, dimensions, vector,
active status and unexpired state to survive final readback. Counts describe
selected documents, not association/sequence regeneration, source eligibility,
all compatible duplicates or physical erasure. Empty scope returns zero counts.
Successful maintenance still purges expired/invalidated projections of any kind;
active unexpired association/sequence rows and original bindings remain unchanged.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_kind_rebuild -v
```

### Experimental purge retires owned source snapshots atomically

`bsc_purge_expired` and the purge phase of `bsc_rebuild_projections` now retire
both expired/invalidated experimental projections and their exact owned
`bsc_source_bindings_v1` rows in the same SQLite write transaction. Selection is
restricted to the server-derived namespace/workspace; active unexpired and
foreign-scope projections and bindings remain unchanged. Selection is frozen
once per maintenance transaction, rather than evaluating two expiry cutoffs.

```python
# Explicit maintenance on an isolated LocalClient or authenticated RemoteClient:
client.bsc_purge_expired()  # {"purged_count": <projections removed, not bindings>}
client.bsc_rebuild_projections()  # same retirement, then compatible documents
```

A missing binding table stays absent: maintenance neither creates it nor adopts
legacy links. An incompatible table layout refuses before any projection or
document mutation. A selected binding with a different database, scope or source
identity also refuses; maintenance does not guess ownership or delete a foreign
binding. A final readback verifies each selected projection and binding is absent
before the purge is acknowledged. A discarded deletion refuses and rolls back
both tables. Later encoding/document failure in rebuild also restores its purge
and binding retirement. Unkeyed repeated purge returns zero after successful retirement;
keyed original-result replay is described below.

This is logical cleanup of explicitly selected derived IDs/hashes, not physical
erasure, a sweep of pre-existing orphan bindings, source/audit deletion, backup
reconciliation, automatic ingestion or a migration/adoption path. It does not
attest projection meaning or relax canonical memory read admission. Maintenance
is whole-scope work, not a bounded-latency recall promise. Complete experimental
recovery/retention and representative multi-session usefulness
remain open; source acceptance is not release/deployment or production activation.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_binding_retirement tests.test_bsc_kind_rebuild tests.test_bsc_source_binding -v
```

### Experimental association writes share one replay ledger

`bsc_put_association` accepts an optional `request_id` through direct Store,
Service/LocalClient, authenticated HTTP and `memory_bsc_put_association` MCP.
The first keyed write atomically commits its projection, any exact source
binding and original response in the existing local request ledger. Identical
retries return that response without a second projection or binding, including
after restart. Payload defaults are normalized by the Store signature; the
ledger also binds namespace, workspace and actor agent/deployment/workspace.
Reusing a key for a different payload or identity refuses with
`idempotency_conflict` (HTTP 409). Keys are database-wide, not a per-actor pool.
Omitted or null keys intentionally create independent projections.

```python
args = dict(subject="Cedar", relation="owner", value="Mira", dimensions=256,
            memory_id=reviewed_id, request_id="reviewed-association-1")
first = client.bsc_put_association(**args)
assert client.bsc_put_association(**args) == first
```

Public writes include one successful audit in the same transaction; a binding,
request-persistence or success-audit failure rolls back the entire write. Direct
Store calls share replay and projection/binding atomicity but do not add the
Service-owned audit. Concurrent callers share SQLite transaction serialization;
this is not an external distributed lock. Replaying a direct Store receipt
through Service does not add a retroactive successful audit. Existing historical
keys whose operation/hash differs refuse; no legacy receipt is silently adopted.

A replay response is an **original write receipt**, not current eligibility or
recall. It can retain the original active status after invalidation/purge, but
never recreates the projection or binding. Source policy still controls actual
queries. Request receipts are retained evidence; this change does not establish
physical erasure or full retention/recovery compatibility. Sequence, invalidation,
purge, rebuild and recovery replay are documented on this page; these narrow
contracts do not establish complete experimental recovery or retention.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_association_replay -v
```

### Experimental sequence writes preserve ordered replay identity

`bsc_put_sequence` and MCP `memory_bsc_put_sequence` now share the same local,
actor/scope-bound request ledger for direct Store, Service/LocalClient and
authenticated HTTP calls. The first keyed write atomically persists its sequence,
exact linked-source binding and original response. Repeating the same ordered
items, dimensions, source and expiry returns that response without creating a
second projection or binding. Reusing the database-wide key with changed items
(including a different order), dimensions, source, expiry, operation or actor/scope
refuses with `idempotency_conflict` (HTTP 409). Omitted and null keys remain
independent successful writes. Omitted optional values match explicit Store
signature defaults; order and existing symbol/integer-vector semantics are not
normalized away. Public adapters retain their existing input validation.

```python
args = dict(items=["review", "approve"], dimensions=256,
            memory_id=reviewed_id, request_id="reviewed-sequence-1")
first = client.bsc_put_sequence(**args)
assert client.bsc_put_sequence(**args) == first
```

Public success audit joins the transaction exactly once; binding, receipt or
success-audit append-then-fail rolls back the projection and all associated
writes. Direct Store calls do not create Service audit events, and public replay
of a direct receipt does not retroactively add one. Caller-owned rollback remains
rollback, not a certified commit. Concurrent callers serialize through SQLite,
not a distributed lock. No new core schema, production data adoption or backfill
is introduced.

Restart/replay after invalidation or purge returns the **original write receipt**
without recreating the projection or binding. Its original active status is not
current eligibility; actual queries still enforce source admission and exact
snapshot binding. Retained request evidence is not physical erasure. Invalidation replay is described
below; maintenance replay is documented on this page. Bounded historical orphan
reconciliation is documented below; complete experimental
recovery/retention and older-reader rollback remain separate unmet criteria.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_sequence_replay tests.test_bsc_association_replay -v
```

### Experimental invalidation retries preserve the original selection outcome

`bsc_invalidate_projection` and MCP `memory_bsc_invalidate_projection` share
one actor/scope-bound local request ledger across direct Store, Service/LocalClient
and authenticated HTTP. The first keyed call atomically records its original
`invalidated_count` with the status changes. Identical retries return that count,
including after restart or purge, without invalidating newly created matching
rows. This is a historical operation receipt, **not a current matching-row count**
or a claim that all future projections are invalidated.

```python
args = dict(memory_id=reviewed_id, request_id="invalidate-reviewed-source-1")
first = client.bsc_invalidate_projection(**args)
assert client.bsc_invalidate_projection(**args) == first
```

Selectors retain their existing union semantics: `projection_id`, `memory_id`
and `document_name` each select active rows in the current namespace/workspace;
overlapping rows count once. No selector is a successful zero-row no-op, not
an invalidate-all command. Omitted/null request IDs perform independent calls
and report each call's actual count. Omitted optional selectors match explicit
null defaults. A reused database-wide key with changed selectors, operation,
actor agent/deployment/workspace or Store scope refuses with
`idempotency_conflict` (HTTP 409), even when both selectors would match no rows.

Public success audit joins the transaction exactly once. Receipt or success-audit
append-then-fail rolls back statuses and the receipt; caller-owned rollback does
not certify a committed mutation. Direct Store calls do not add Service audit,
and public replay of their receipt does not add one retroactively. Concurrent
callers serialize through SQLite; this is not distributed locking. Source
eligibility, linked snapshot admission, retention and query authorization remain
unchanged. Retained request receipts are evidence, not physical erasure.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_invalidation_replay -v
```

### Experimental purge retries never select newly eligible rows

`bsc_purge_expired` and MCP `memory_bsc_purge_expired` accept an optional
`request_id` across direct Store, Service/LocalClient and authenticated HTTP.
The first keyed call atomically removes its frozen same-scope expired/invalidated
projection selection and owned source bindings, then records the original
`purged_count`. Repeating that key returns the original count, including after
restart, **without selecting or deleting later expired/invalidated rows**.
An originally empty selection stays a zero-count receipt even if rows become
eligible afterward. Use a new request ID or an explicit unkeyed call for new work.

```python
args = dict(request_id="reviewed-purge-1")
first = client.bsc_purge_expired(**args)
assert client.bsc_purge_expired(**args) == first
```

Keys are database-wide and bound to the operation, server-derived namespace and
workspace, and actor agent/deployment/workspace. A reused key with a changed
identity or operation refuses with `idempotency_conflict` (HTTP 409), not cleanup.
Omitted/null keys retain independent maintenance and each call's actual count.
Public success audit commits in the same transaction exactly once; receipt or
success-audit append-then-fail restores projections, bindings, request and audit.
Caller-owned rollback is not an acknowledged commit. Direct Store receipts
share replay with adapters but do not create or retroactively add Service audit.
SQLite serializes concurrent calls; no external distributed lock is claimed.

The receipt is historical evidence, not a current eligible-row inventory,
proof of physical erasure, source/audit deletion or a complete retention result.
Missing/incompatible binding-table admission, exact ownership, final absence
readback, authorization, scope and source eligibility remain unchanged. No
production migration, ingestion, approval, adoption or read-time write is added.
Rebuild and recovery replay are documented on this page. Bounded historical orphan
reconciliation is documented below; complete experimental
recovery/retention, older-reader rollback and representative multi-session task
benefit remain open. Source verification is not release, deployment or activation.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_purge_replay tests.test_bsc_binding_retirement -v
```

### Experimental recovery retries preserve the original status-change receipt

`bsc_recover_projections` and MCP `memory_bsc_recover_projections` accept an
optional `request_id` across direct Store, Service/LocalClient and authenticated
HTTP. The first keyed call atomically reactivates its selected invalidated
projections and records the original `recovered_count`. Identical retries,
including after restart or subsequent purge, return that historical count without
recovering later invalidated rows or recreating missing projections/bindings.
An originally empty keyed selection remains zero even when rows later match.
Use a new key or an explicit unkeyed call for new maintenance.

```python
args = dict(memory_id=reviewed_id, request_id="reviewed-recovery-1")
first = client.bsc_recover_projections(**args)
assert client.bsc_recover_projections(**args) == first
```

The `projection_id` and `memory_id` selectors preserve their union semantics;
overlapping rows count once within the Store's server-derived namespace/workspace.
No selector is a successful zero-row no-op, never recover-all. Omitted/null keys
remain independent calls reporting their actual status-change count. Omitted
optional selectors match explicit null defaults. Database-wide keys bind the
operation, both selectors, Store scope and actor agent/deployment/workspace;
changed reuse refuses with `idempotency_conflict` (HTTP 409).

Public success audit joins the status/request transaction exactly once. Receipt
or success-audit append-then-fail and caller-owned rollback restore prior state.
Direct Store receipts share replay but do not create or retroactively add Service
audit. SQLite serializes concurrent calls; this is not distributed locking.
No schema change, source adoption, new approval, backfill or read-time write is
introduced. Existing historical keys with different hashes/operations refuse;
there is no implicit receipt conversion.

**Recovery means projection status only, not evidence revalidation.** Restoring
`active` does not renew expiry, change source snapshots, resurrect forgotten
memory or bypass scope/provenance/privacy policy. Actual queries continue to
withhold changed, expired and forgotten evidence. A historical positive count
is not current eligibility, physical erasure, complete recovery/retention,
older-reader rollback, deployment or measured multi-session benefit. Bounded
historical orphan reconciliation is documented below; those broader acceptance
criteria remain open.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_recover_replay tests.test_bsc_source_admission -v
```

### Inspect historical experimental BSC source bindings without cleanup

From a source checkout, a local operator can inspect an **existing** SQLite
memory database without initializing, migrating or modifying it. Supply the
previously trusted database identity (for example from a protected recovery
receipt), not a newly inferred identity chosen to make the check pass:

```bash
PYTHONPATH=. python scripts/inspect_bsc_bindings.py \
  --database /local/path/memory.db \
  --expected-database-id "$REVIEWED_DATABASE_ID" \
  --namespace reviewed-namespace --workspace reviewed-workspace --limit 100
```

This is deliberately a **local operator CLI**, not an HTTP/MCP tool or a tenant
permission check. Filesystem access authorizes the operator; namespace/workspace
are explicit local selection, never an authenticated remote caller's scope.
The Python helper requires an existing read-only Store. Identity, schema and
page reads share one pinned admitted SQLite snapshot. Absent optional binding
metadata returns `binding_table=absent` without creating it; incompatible binding
schema, unavailable projection relation, missing database or wrong identity
refuses with exit 2 and a fixed content-free diagnostic. It does not retry writes.

`bsc-binding-inspection-v1` returns at most 500 same-scope binding identifiers
(default 100), sorted by projection ID, with page-local counts and classifications:

- `orphan`: matching database identity, no projection currently exists with that ID.
- `retained`: matching database, projection scope and linked memory identity.
- `ambiguous`: database identity or an existing projection's scope/source disagrees.

No source text, source-content digest, memory ID or foreign-scope binding is
returned. `retained` is **not** proof of recall eligibility, freshness, semantic
support or authenticity. `orphan` is **not** proof that deletion is authorized.
The command always returns `read_only=true` and `deletion_authorized=false`;
`--apply` is unsupported and rejected. It never deletes/recreates projections,
repairs evidence, changes receipts or writes an audit record.

When `has_more=true`, pass the exact `next_after` as `--after` to continue.
`counts` apply only to the returned page (`count_scope=returned_page`).
`exhaustive=true` only describes an untruncated first page of that read snapshot,
not every tenant or future state. Later pages open fresh snapshots; concurrent
changes can affect subsequent pages, so pagination is not a frozen cleanup plan.
Keep the response within the operator's authorized environment.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_binding_inspection -v
```

### Explicitly reconcile a bounded selection of historical orphan bindings

From a source checkout, `scripts/reconcile_bsc_bindings.py` is a **local operator
command**, not an HTTP/MCP operation or remote tenant authorization mechanism.
It requires an existing database, independently trusted database identity and
explicit namespace/workspace. It never initializes, migrates or backfills schema.
Select 1–100 projection IDs (repeat `--projection-id`), reviewed using the
inspection command above. Targets are sorted and deduplicated. Selection is only
those exact IDs, not a scope-wide sweep or an automatically advancing page.

```bash
# Preview only: no database writes, receipt or audit event.
PYTHONPATH=. python scripts/reconcile_bsc_bindings.py \
  --database /local/path/memory.db \
  --expected-database-id "$REVIEWED_DATABASE_ID" \
  --namespace reviewed-namespace --workspace reviewed-workspace \
  --projection-id "$REVIEWED_ORPHAN_ID"

# Separately authorized apply: same arguments, plus these explicit flags.
# Run only after obtaining permission for this particular database and selection.
PYTHONPATH=. python scripts/reconcile_bsc_bindings.py \
  --database /local/path/memory.db \
  --expected-database-id "$REVIEWED_DATABASE_ID" \
  --namespace reviewed-namespace --workspace reviewed-workspace \
  --projection-id "$REVIEWED_ORPHAN_ID" \
  --apply --actor reviewed-local-operator --request-id unique-cleanup-request
```

Dry-run is the default and requires a read-only Store. `--apply` requires an
explicit actor label and request ID (nonblank, control-free, at most 128
characters). These labels bind replay/audit but **do not authenticate a person**;
filesystem operator access is the authorization boundary. An inspection report
or an `orphan` classification is not permission to mutate production.

Each preview shares one admitted read snapshot. `orphan` means a same-scope
binding with matching database identity and no existing projection; `retained`
means its existing projection's scope/source agrees; `ambiguous` means identity,
scope or source disagrees. `absent` conflates missing and foreign-scope bindings.
Optional binding-table absence is reported, not initialized; incompatible tables,
missing projection relation and identity mismatches refuse. Reports contain no
source text, source-content hash, memory ID or foreign binding metadata.

Apply takes one SQLite write transaction **before** identity/schema/selection
reads and rechecks every explicit target, independently of any earlier preview.
Every selected target must still be an exact owned orphan: absent, retained or
ambiguous targets refuse the entire batch. Only binding rows are deleted; source
memories and unselected projections/bindings are unchanged. Deletions, request
receipt and exactly one content-free success audit commit atomically. Final
readback, after receipt/audit hooks, verifies every selected binding and projection
is absent and the saved receipt matches. Discarded writes, receipt/audit failures
and late recreation roll back all operation writes. No uncertain write is retried.
CLI failures return exit 2 with a fixed diagnostic and no partial success counts.

The `bsc-binding-reconciliation-v1` response reports `dry_run`,
`would_delete_count`, `deleted_count`, `selection_scope=explicit_ids_only`, and
per-ID classifications. Apply additionally returns `absence_verified=true`, actor,
request ID and `receipt_scope=original_transaction`. Same actor/database/scope/ID
set and request ID return the **original receipt**, including after restart,
without deleting subsequently recreated or newly orphaned rows. Changed payload,
actor, scope or operation under the same key refuses. This historical receipt is
not proof of current absence; run a fresh preview for present state. Use a new
request ID only for separately reviewed new work. Internal helper calls joining
an outer transaction are not durable until that caller commits.

This is logical retirement of selected derived metadata, not physical erasure,
source/audit deletion, backup reconciliation, source revalidation, eligibility
repair, a migration, full experimental retention/recovery or older-reader rollback
acceptance. No production cleanup or deployment is implied by fixture verification.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_binding_reconciliation tests.test_bsc_binding_inspection -v
```

### Canonical recovery commits complete BSC payload state

`python -m palimpsest.recovery_drill` now emits **palimpsest-recovery-v4**.
Its inventory includes `bsc_recovery_payload_sha256`: per-table commitments for
experimental projections and exact source bindings, optional native text/role/
sequence projection tables, original request receipts and audit events. Rows are
streamed in deterministic complete typed order; BLOBs are hashed without
hex-expanding them. Absent optional tables differ from empty tables. Neither
projection values/vectors nor source text/request identifiers are exposed by
these commitments. SQLite integrity and equal row counts alone cannot detect a
valid same-count payload substitution during staging; the new check refuses
publication in both backup and restore rather than certifying a changed copy.

From the source checkout, with **previously trusted identity**, private owned
0700 output directories and separately authorized disposable paths:

```bash
PYTHONPATH=. python -m palimpsest.recovery_drill backup SOURCE NEW_BACKUP \
  --evidence NEW_MANIFEST --expected-database-id TRUSTED_DATABASE_ID
PYTHONPATH=. python -m palimpsest.recovery_drill restore-drill NEW_BACKUP NEW_DRILL_DB \
  --evidence NEW_MANIFEST --expected-database-id TRUSTED_DATABASE_ID
```

Existing capture/attribution sidecar binding, custody, exclusive publication and
original receipt replay remain required. Older v1/v2/v3 manifests are refused,
not silently converted: preserve historical artifacts and create a new v4 unit
only from a separately authorized intact source with matching keys. Do not edit
an old version field to manufacture evidence. The baseline already supported
same-identity BSC round-trip and original receipt replay; these are retained
coverage, **not newly implemented capabilities**.

### Compare an old backup against current retained memory state

Before contemplating a restore, a local operator can inspect a **canonical v4
backup** against an explicitly selected current database, using an independently
trusted database identity and scope:

```bash
PYTHONPATH=. python scripts/compare_recovery_state.py \
  --backup BACKUP_DB --evidence BACKUP_MANIFEST --current CURRENT_DB \
  --expected-database-id TRUSTED_DATABASE_ID \
  --namespace AUTHORIZED_NAMESPACE --workspace AUTHORIZED_WORKSPACE
```

This existing-only, read-only command returns content-free counts. Exit **0** means
the compared scoped memory, retained forget and BSC state are unchanged; exit **2**
means they differ and inspection is blocked; exit **1** means identity, artifact,
schema, history or input validation refused. A real forget after backup reports a
newly deleted row and blocks the comparison. Missing rows, equal-count content or
lifecycle changes, additional rows and new forget events also block. Changed or
missing historical forget events refuse rather than silently certifying unknown
history. An absent current database is never created; an empty/unknown backup
scope refuses. Other scopes' retained rows are not returned or compared.

The version-2 comparison also commits complete typed rows for scoped experimental
`bsc_projections` and exact-source `bsc_source_bindings_v1`, source-owned native
text/role/sequence projections, scoped `bsc_*` audit events and request receipts
linked by request ID to those audit events. Same-count vector, binding, identity,
receipt or audit-payload changes block, as do added or removed compared rows.
`bsc_state.changed_tables` contains only fixed table names, never IDs, content,
vectors or internal digest values. Native scope comes from the current memory
row, not the projection's claimed identity. An orphan native row anywhere in the
database conservatively refuses comparison because its scope cannot be derived.

Optional-table schemas are inspected without initialization. **Database-wide**
absence is distinct from a present empty table, so optional schema installation
can block a comparison even when another scope caused it; this is not evidence
that that scope's content changed. Incompatible optional layouts refuse.

The request ledger itself has no scope columns. **Unaudited direct-Store receipts
are not compared or certified** (`unscoped_receipts_compared=false`); audit linkage
is bounded observation, not new authenticated ownership or reconstruction of
historical scope. This remains an explicit recovery gap, not a full receipt or
all-engine comparison (`full_engine_state_compared=false`).

The default and maximum are **10,000 rows per table per snapshot** (lower with
`--max-rows`); a 16 MiB aggregate cell-payload bound per compared table and a
1 MiB manifest bound refuse oversized inputs. SQL work is checked against
`--timeout` (default 30 seconds); filesystem hashing and Store admission can
finish before a subsequent deadline refusal, so this is not a hard wall-time
process kill. No partial comparison is reported as unchanged.

**This is NOT a readiness certificate or restore gate.** Every result explicitly
sets `promotion_authorized=false` and `complete_deletion_history_proven=false`.
The two admitted read snapshots are individually pinned, not simultaneous or a
continuous lock: a later commit is observed by the next invocation. Artifact
hash binding is not authenticated origin. This covers memory rows, retained
forget-event history and the bounded BSC state described above, not every engine
table, unaudited direct receipts, erased/lost history, external
vector cleanup, production recovery or complete deletion reconciliation. It does
not copy keys, restore, reconcile, apply, promote, revalidate or erase anything;
`restore-drill` remains an isolated historical-snapshot drill, not live promotion.
Filesystem operator access is not remote tenant authentication. Only disposable
fixtures have been exercised; no HTTP/MCP endpoint or production action is added.
