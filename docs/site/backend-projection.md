# Explicit derived-vector projection

Use this operator tool when changing a [derived-vector destination](backend-switching.md)
and you already have current, known record identities. It copies existing
vectors and metadata; it does not embed text, discover keys, or copy facts,
evidence, revisions or credentials. SQLite remains authoritative. Do not point
this tool at an [OpenSearch authority index](opensearch-memory-authority.md).
It does not move record authority or run automatically when the selector changes.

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

Identical records skip without a write. Occupied mismatching keys require the
additional explicit `--replace` flag with `--apply`. Backend-specific checks
still apply: `--replace` does not bypass incompatible-space refusal or
authorization. An acknowledged write must pass vector and metadata readback
before it counts as copied or replaced. An exception during the write is an
uncertain outcome, not a verified readback. Nonunit versioned vectors are not
silently normalized into valid matches.

Source content and metadata are copied defensively, reread immediately before writing and checked again after destination verification. Source changes invalidate success. There is no lock across heterogeneous services: external changes after the last check, filesystem swaps, concurrent destination overwrites and late deletions remain possible. Run only against operator-controlled, quiesced derived sources. Caller-provided identity hashes are not current authoritative Store eligibility proof, so do not use this tool to resurrect stale/forgotten authoritative facts.

## Interruption and resume

A failed or uncertain write stops the batch without mutation retry. The destination may already contain that record. Rerun explicitly after diagnosis: reconciliation reads the real destination and skips identical records rather than trusting an offset or journal. A successful final read is an observation, not a permanent migration or deletion guarantee. Partial writes are not rolled back automatically and prior successful writes remain visible.

The deadline is cooperative, finite and positive up to 300 seconds (CLI default:
30 seconds). It is checked between inspections, reads and writes, and cannot
forcibly interrupt a driver call already executing; configure per-backend
transport deadlines too. Counts distinguish unavailable, failed and
not-attempted records. CLI startup/configuration and existing-writer opening
precede the copy operation's deadline; it is not a process kill timer.

Exit status: `0` successful verification/dry-run classification without conflicts; `1` a completed report with blocked/failed work; `2` invalid input, unavailable configuration or cleanup failure. Outputs never include record keys, raw metadata, endpoint URLs or credentials. Keep candidate manifests private, because they contain identifiers/hashes. Commands do not mutate the source, initialize indexes, create schema journals, or acknowledge historical cleanup obligations.

See the pinned [projection command and copy loop](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/palimpsest/backend_projection.py#L149-L330)
and [projection tests](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/tests/test_backend_projection.py).
Regression coverage uses disposable SQLite and a loopback Elasticsearch
protocol fixture, not a live vendor deployment or an authoritative migration.
