# Projection recovery and replay

Trace invalidation, purge and recovery without silently changing the selected records.

## Experimental invalidation retries preserve the original selection outcome { #experimental-invalidation-retries-preserve-the-original-selection-outcome }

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

## Experimental purge retries never select newly eligible rows { #experimental-purge-retries-never-select-newly-eligible-rows }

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
See [rebuild replay](bsc-experimental.md) and the recovery checks here. Bounded historical orphan
reconciliation is documented below; complete experimental
recovery/retention, older-reader rollback and representative multi-session task
benefit remain open. Source verification is not release, deployment or activation.

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_purge_replay tests.test_bsc_binding_retirement -v
```

## Experimental recovery retries preserve the original status-change receipt { #experimental-recovery-retries-preserve-the-original-status-change-receipt }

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

## Inspect historical experimental BSC source bindings without cleanup { #inspect-historical-experimental-bsc-source-bindings-without-cleanup }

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

## Explicitly reconcile a bounded selection of historical orphan bindings { #explicitly-reconcile-a-bounded-selection-of-historical-orphan-bindings }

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

## Canonical recovery commits complete BSC payload state { #canonical-recovery-commits-complete-bsc-payload-state }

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

## Compare an old backup against current retained memory state { #compare-an-old-backup-against-current-retained-memory-state }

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

[← Techniques](engine-techniques.md)