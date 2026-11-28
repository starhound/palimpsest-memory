# Backup and recovery

## Recover the evidence, not only the database

Use the canonical `palimpsest.recovery_drill` module. It creates identity-bound backup evidence and validates restore artifacts, including required capture and attribution keys. A plain file copy or SQLite integrity result alone is not a proven recovery unit.

```bash
python -m palimpsest.recovery_drill --help
python -m palimpsest.recovery_drill backup --help
python -m palimpsest.recovery_drill restore-drill --help
```

Choose source, output, evidence, and expected database identity according to that command's current schema. Keep backup directories owner-only and off public documentation/artifact uploads. Never run a restore drill over the live path.

## Required checks

- Obtain expected identity independently from the running service and your inventory.
- Preserve required `<database>.capture-key` and `<database>.attribution-key` with correct custody.
- Back up other configured SQLite projections separately and preserve destination identity.
- Verify manifest/artifact binding, SQLite integrity, scoped record counts, and target Store/Service admission on a new path.
- Reconcile forgotten/deleted records since the snapshot before promoting restored data.

Do not generate replacement evidence keys to make a restore appear valid. Missing or substituted keys must refuse. Ordinary admission of a current checkpointed restore uses `Store(path)`; `expected_database_id` is an explicit migration parameter, not a generic constructor assertion. Compare health identity after admission instead.

## Deletion limits

A tombstone prevents ordinary recall, not forensic media recovery. Immutable evidence, audit/replay history, backups, and delivered messages have distinct retention. Unknown destination obligations cannot certify external deletion. Use retention preview and receipts; communicate partial outcomes accurately.
