# Experimental projection contracts

Check vector identity, source snapshots, rebuild and replay requirements before testing writes.

## Experimental projection queries require exact vector identity { #experimental-projection-queries-require-exact-vector-identity }

The experimental `bsc_query_association` and `bsc_query_sequence` operations
query explicitly written `bsc_projections`, **not** the source-authorized
`bsc_association_recall` / `bsc_sequence_recall` [paths](bsc-projection.md). Association selection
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

## Experimental linked projections honor source read admission { #experimental-linked-projections-honor-source-read-admission }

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

## Experimental BSC MCP result envelopes { #experimental-bsc-mcp-result-envelopes }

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

## Experimental linked projection source snapshots { #experimental-linked-projection-source-snapshots }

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

## Experimental rebuild retries retain the original result { #experimental-rebuild-retries-retain-the-original-result }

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

## Experimental rebuild is document-kind safe and transactional { #experimental-rebuild-is-document-kind-safe-and-transactional }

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

## Experimental purge retires owned source snapshots atomically { #experimental-purge-retires-owned-source-snapshots-atomically }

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

## Experimental association writes share one replay ledger { #experimental-association-writes-share-one-replay-ledger }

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

## Experimental sequence writes preserve ordered replay identity { #experimental-sequence-writes-preserve-ordered-replay-identity }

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

[← Techniques](engine-techniques.md) · [Next: Projection recovery and replay →](bsc-recovery.md)