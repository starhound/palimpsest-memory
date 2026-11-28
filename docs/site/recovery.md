# Backup and recovery

## Choose the recovery unit

| Data | Recovery unit | Not a substitute |
| --- | --- | --- |
| SQLite authority | Identity-bound SQLite backup, manifest/evidence, required keys; preserve operator configuration and independently retained audit anchors separately. | Live file copy, index export, health, or a synthetic corpus snapshot. |
| SQLite-derived vector/search state | Preserve independently where needed; rebuild only from authoritative eligible records with the correct model, dimension and destination identity. Reconcile outstanding cleanup and history. | Treating a vendor index or migration-history snapshot as the authoritative database. |
| OpenSearch authority | OpenSearch snapshot of the authoritative index; separately protect scope, index/mapping identity, embedding configuration and service credentials. Restore into an isolated cluster/index and test the authority adapter against it. | SQLite recovery tools, an optional OpenSearch projection, or a fresh initialization of an empty index. |

## Recover the evidence, not only the database

Use the canonical `palimpsest.recovery_drill` module. It creates identity-bound backup evidence and validates restore artifacts, including required capture and attribution keys. A plain file copy or SQLite integrity result alone is not a proven recovery unit.

```bash
python -m palimpsest.recovery_drill --help
python -m palimpsest.recovery_drill backup --help
python -m palimpsest.recovery_drill restore-drill --help
python -m palimpsest.recovery_drill rollback-check --help
```

Choose source, output, evidence, and expected database identity according to that command's current schema. Keep backup directories owner-only and off public documentation/artifact uploads. Never run a restore drill over the live path.

## Required checks

- Use a database identity recorded in trusted inventory before the incident; cross-check authenticated health, not a newly generated or merely self-asserted identity.
- Preserve required `<database>.capture-key` and `<database>.attribution-key` with correct custody.
- Protect source connection material and its configured key custody, operator sidecars, audit signing material and external stores according to their own recovery contracts. Do not assume the database drill backs up or decrypts every configured source/provider.
- Verify manifest/artifact binding, SQLite integrity, scoped record counts, and target Store/Service admission on a new path.
- Reconcile forgotten/deleted records since the snapshot before promoting restored data.

Do not generate replacement evidence keys to make a restore appear valid. Missing or substituted keys must refuse. Ordinary admission of a current checkpointed restore uses `Store(path)`; `expected_database_id` is an explicit migration parameter, not a generic constructor assertion. Compare health identity after admission instead.

Run `rollback-check` to inspect a validated backup without promoting it. `PYTHONPATH=. python scripts/compare_recovery_state.py --help` exposes a separate read-only comparison against an isolated current SQLite snapshot; a bounded comparison is neither cutover authorization nor proof that records outside its compared population match. Source: `palimpsest/recovery_drill.py`, `palimpsest/recovery_current_state.py`, `scripts/compare_recovery_state.py`, `palimpsest/recovery.py` (compatibility commands are not the drill).

## Schema admission and migration

Stop on an unrecognized or invalid checkpoint. Keep the original database, WAL/sidecars and deployment revision as evidence. `palimpsest/schema.py` checks the core layout; `palimpsest/extension_migrations.py` checks and applies registered extension checkpoints through the Service startup path. Validate the intended new Store/Service against an isolated restore before allowing it to open the only live copy.

For a refused legacy predecessor, `python -m palimpsest.legacy_schema_preflight --help` describes the read-only evidence check. `python -m palimpsest.legacy_migration --help` describes the narrowly admitted conversion to a **new** path, with expected database ID and dry-run support. A recognized predecessor is not automatically an eligible migration source. Do not delete checkpoints or use these commands to force admission. See `palimpsest/legacy_schema_preflight.py` and `palimpsest/legacy_migration.py`.

Authority changes are not schema migrations. There is no supported automatic SQLite↔OpenSearch migration, dual-write or fallback. An OpenSearch dimension/model change calls for a separately planned index/re-embedding and rollback path. See [index lifecycle and limits](opensearch-memory-authority.md#backup-restore-and-index-lifecycle) and [derived projection](backend-projection.md); those workflows are not interchangeable.

## Deletion limits

A tombstone prevents ordinary recall, not forensic media recovery. Immutable evidence, audit/replay history, backups, and delivered messages have distinct retention. Unknown destination obligations cannot certify external deletion. Use retention preview and receipts; communicate partial outcomes accurately.

In SQLite, use `retention_preview` (`retention-purge-v1`) for the scoped plan and its hash. Review eligible, held and cleanup counts; run `retention_execute` only with the returned `now`, policy version and preview hash, explicit confirmation, same authorized scope/actor and a stable request ID. If the live plan changed, preview again. Read back with `retention_receipt` under the same actor. `partial_policy_hold` and `partial_vector_cleanup_pending` are not completion; even `local_payload_purge_complete` is local-payload-only, not a disk scrub or proof of external deletion. `forget_cleanup_process` handles known jobs separately; retained migration snapshots can block a purge. See `palimpsest/retention.py`, `palimpsest/vector_invalidation.py`, and the [operation catalog](reference/operations.md#retention_preview).

OpenSearch `memory_forget` removes searchable content/vector from the current document via a revision-checked tombstone; there is no SQLite-style retention preview/receipt there. Protect and expire snapshots separately, and reconcile post-snapshot forgets and corrections before promoting any restored authority (`palimpsest/opensearch_authority.py`).
