# Persistent BSC and literal recall

Build a projection, then look up a named association or an explicit sequence.

## Explicit persistent BSC projection { #explicit-persistent-bsc-projection }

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

## Explicit role-bound association recall { #explicit-role-bound-association-recall }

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

## Explicit persistent episode steps { #explicit-persistent-episode-steps }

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

[← Techniques](engine-techniques.md) · [Next: Python client examples →](bsc-client.md)
