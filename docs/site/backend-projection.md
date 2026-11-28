# Explicit derived-vector projection

This operator tool copies already-derived vectors for an explicit finite set of known keys and complete expected identities. SQLite remains authoritative for memory. This is **not an authoritative memory backfill, a distributed transaction, or a retention/deletion certificate**. Selecting a backend never runs this tool automatically.

## Default dry run

Prepare a local JSON file containing `[key, complete_expected_identity]` pairs. The eight identity fields are model ID, dimension, normalization, content SHA-256, namespace, workspace, source revision and generation policy. Limit: 1,000 unique records and a 1 MiB CLI input file. Configure the source with `PALIMPSEST_NATIVE_VECTOR_*` and the destination independently with `PALIMPSEST_DESTINATION_VECTOR_*`; each follows the documented fixed backend factory fields.

```bash
python -m palimpsest.backend_projection --records /local/private/known-records.json
```

Dry run performs inspections and reads only, never initializes an index, and reports sanitized aggregate counts. An occupied mismatching destination is a conflict and makes `ok` false, even in dry run. Missing/malformed source records are not successful work. It does not enumerate unlisted records or certify whole-index parity.

## Explicit application

```bash
python -m palimpsest.backend_projection --records /local/private/known-records.json --apply --deadline 30
```

The destination index/table must already exist and inspect ready. SQLite application opens only the existing table in SQLite `mode=rw`; neither absent files nor missing tables are created. Remote indexes remain operator-initialized separately. At the programmatic API, callers prepare/open their writer themselves; `project_records` never calls `initialize`.

Identical records skip without a write. Occupied mismatching keys require the additional explicit `--replace` flag. Backend-specific protections still apply: `--replace` does not bypass incompatible-space refusal or authorization. Every write attempt is followed by vector/metadata readback; only verified records increase copied/replaced/verified counters. Versioned nonunit corruption is not silently normalized into an identical record.

Source content and metadata are copied defensively, reread immediately before writing and checked again after destination verification. Source changes invalidate success. There is no lock across heterogeneous services: external changes after the last check, filesystem swaps, concurrent destination overwrites and late deletions remain possible. Run only against operator-controlled, quiesced derived sources. Caller-provided identity hashes are not current authoritative Store eligibility proof, so do not use this tool to resurrect stale/forgotten authoritative facts.

## Interruption and resume

A failed or uncertain write stops the batch without mutation retry. The destination may already contain that record. Rerun explicitly after diagnosis: reconciliation reads the real destination and skips identical records rather than trusting an offset or journal. A successful final read is an observation, not a permanent migration or deletion guarantee. Partial writes are not rolled back automatically and prior successful writes remain visible.

The optional API/CLI deadline is cooperative, finite and positive up to 300 seconds. It is checked between inspections, reads and writes, and cannot forcibly interrupt a driver call already executing; configure per-backend transport deadlines too. Counts distinguish unavailable, failed and not-attempted records. CLI startup/configuration and existing-writer opening precede the copy operation's deadline; it is not a total process kill timer.

Exit status: `0` successful verification/dry-run classification without conflicts; `1` a completed report with blocked/failed work; `2` invalid input, unavailable configuration or cleanup failure. Outputs never include record keys, raw metadata, endpoint URLs or credentials. Keep candidate manifests private, because they contain identifiers/hashes. Commands do not mutate the source, initialize indexes, create schema journals, or acknowledge historical cleanup obligations.

Regression coverage uses real disposable SQLite plus loopback Elasticsearch protocol fixtures. No live vendor deployment or production backfill was performed for these tests.
