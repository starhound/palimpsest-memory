# Attribution receipt recovery migration

Attribution receipt IDs, storage keys and seals bind the authority cluster and
concrete index UUIDs that issued them. A receipt index restored under a new
authority therefore remains a **source-authority archive**. Ordinary startup
keeps refusing it, and the stored pin must never be repaired in place.

`palimpsest.opensearch_attribution_recovery` implements the explicit
alternative for operators who must keep already-issued receipt handles usable
on a restored authority. It is a local migration procedure, not a serving
endpoint.

## What the procedure does

1. Reads each named source receipt through the throwaway
   `OpenSearchRetrievalAttribution.for_recovery` view. That view verifies the
   source pins with the original operator key and stays read-only.
2. Writes a fresh, target-bound copy into a separately initialized live receipt
   index. Storage keys and seals are derived from the target authority and
   target receipt index.
3. Re-reads the source and target before writing anything. Source rows must be
   byte-identical to the planned evidence; a target row must be absent or an
   exact target-bound copy already.
4. Preserves the public receipt handle. Feedback keeps its original keyed note
   commitment, which remains bound to the source feedback handle because the
   note is never stored.
5. Returns a content-free plan and report. Counts and per-item digests bind the
   source identity, the restored authority identity, the restored archive pin
   and the declared target receipt pin.

The source receipt index is never written. The migration does **not** silently
rebind rows, change `_meta`, reuse a source seal under a new authority, or
authorize writes through the recovery view.

## Inventory

The operator supplies an exact inventory. Owners are required because receipts
are keyed per owner and the handle alone does not reveal one.

```json
{
  "events": [
    {"id": "<64-hex receipt>", "agent": "<owner agent>", "deployment": "<owner deployment>"}
  ],
  "feedback": [
    {"id": "<64-hex feedback>", "attribution_id": "<64-hex parent receipt>",
     "agent": "<owner agent>", "deployment": "<owner deployment>"}
  ]
}
```

Limits: 1–1000 total items; duplicate IDs, unknown fields, empty owner values,
and a feedback parent that is not in the same inventory are refused.

## Workflow

```python
from palimpsest.opensearch_attribution import (
    AttributionRecoveryBinding, OpenSearchRetrievalAttribution,
)
from palimpsest.opensearch_attribution_recovery import apply, plan

recovery = OpenSearchRetrievalAttribution.for_recovery(
    restored_authority, restored_receipts_backend, key=key, binding=binding)
live = OpenSearchRetrievalAttribution(
    restored_authority, target_receipts_backend, key=key)
live.initialize()

approved = plan(recovery, live, inventory=inventory,
                target_receipts=declared_target_pin)
result = apply(approved, recovery, live, target_receipts=declared_target_pin)
```

`plan` is read-only. `apply` verifies the plan digest, the recovery and live
identities, the declared target pin, every source row and every target row
before its first write. An exact replay returns `status: "noop"` with no writes.
If a target write fails after earlier rows were confirmed, `apply` raises
`AttributionMigrationIncomplete` with an exact partial report; retry the same
verified plan to finish. There is no automatic retry and no cross-index
transaction.

## Refusals

The procedure refuses rather than guesses when:

- the recovery view is not source-bound, or the live view is in recovery mode;
- the operator keys differ, or the source and target authorities are the same;
- the declared target receipt pin is not the live index, or the live index is
  the restored source archive;
- the target authority or receipt mapping does not verify;
- an inventory item is malformed, duplicated, unowned or missing at the source;
- a source seal or aggregate commitment does not verify;
- a valid target row disagrees with the source;
- the plan digest, counts, scope or identity changed after planning;
- the source changes after planning (checked again before and after writes).

## Limits

- The query and note are not stored, so a later identical retrieval on the
  target derives a **new** target-bound handle. Migrated handles are not a
  deduplication guarantee.
- `note_commitment` remains a source-keyed commitment; it is not recomputed for
  the target.
- A receipt commits to a memory revision selector. Resolving that revision
  live additionally requires the restored memory row to exist and to satisfy
  the authority's own eligibility rules.
- This migrates attribution receipt metadata only. It is not a memory, audit,
  credential or index-snapshot recovery procedure.
