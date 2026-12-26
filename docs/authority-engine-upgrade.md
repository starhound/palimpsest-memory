# Authority engine upgrade: rehearsal, cutover and rollback

Tools: `scripts/authority_upgrade_rehearsal.py` (disposable rehearsal and a read-only post-cutover probe) and
`scripts/authority_upgrade_backup.py` (backup-first checklist). Neither is part of the wheel.

An authority service is `python -I -m adapters.palimpsest_mcp_http --storage-backend opensearch ...` running from
one runtime directory (a virtualenv holding the `palimpsest-memory` wheel). An upgrade replaces only that
directory; the OpenSearch indexes, credentials, environment files and units are untouched. Rollback points the
unit back at the previous runtime directory. Keep that directory until the upgrade is accepted.

## 1. Required serving flags

| Flag | Why |
| --- | --- |
| `--authority-exact-revision-metadata` | Also enables `memory_inspect(id, retention_only=true)`, which remote maintenance needs to prove a record was forgotten. Without the flag the tool answers `retention check unavailable`. |
| `--authority-candidate-index INDEX` | Candidate capture and listing. Unchanged by the upgrade. |

All other flags, `PALIMPSEST_COGNITION=1` and the environment file stay exactly as they are. Do not add
`--initialize-authority` to a serving unit (section 3).

## 2. Rehearsal (disposable data only)

`authority_upgrade_rehearsal.py run` refuses any OpenSearch that is not a loopback node whose cluster name is
`pal-upgrade-rehearsal`, generates throwaway MCP tokens and uses a deterministic fake embedding endpoint. Operator
inputs: the old and new runtime directories and a snapshot of the default authority index (`_mapping.json`,
`_settings.json`, `_search.json`). The sequence, for the default scope (the restored snapshot) and a synthetic
profile scope:

1. the old engine's `--initialize-authority` runs once (creates the candidate and profile indexes; verifies the restored index);
2. old engine serves: health (read and write), browse, search, remember, inspect, `retention_only` (must be refused), candidate capture and list, forget, forgotten record hidden;
3. new engine serves the same index with the production flags: the same suite, now with `retention_only` retained then not retained; an old client library also runs the suite against the new server; a read-only `smoke` probe runs;
4. new remote-maintenance tooling binds working sets and rechecks after a forget, against the old authority and the new one;
5. old engine serves the same index again and the suite passes (records, tombstones and candidates written by the new engine are read correctly);
6. after every serve phase the mapping digest, the settings and a digest of every originally restored document are unchanged;
7. the new engine's `--initialize-authority` runs on a copy of the restored index, then the old engine serves that copy.

Result on the build from commit `aaa2a06` (OpenSearch 3.9.0, one node, 100 restored documents): every step above
passed; the old engine refused `retention_only`, the new engine returned `retained: true` then `false`; maintenance
against the old authority reported `recheck: unavailable` and left the set intact, against the new authority it
reported `recheck: invalidated`; restored documents and mappings were byte-identical in every phase.

## 3. Is an additive mapping upgrade required?

Not for an index that already has the current mapping generation. `OpenSearchAuthority.initialize()` creates a
missing index, and for an existing one only issues `PUT _mapping` when the index is the older (legacy) generation
(missing the history, temporal, retention or correction fields, or the `revision_retention` `_meta` generation).
Serving without `--initialize-authority` refuses a legacy index (`requires --initialize-authority history upgrade`)
rather than adapting it.

Rehearsed: a snapshot with the current generation was served by the new engine with no initialization, and the new
engine's `--initialize-authority` changed neither its mapping, its settings nor its document count. Implication:
no mapping step is needed and rollback has no data step. Compare the production `mappings_sha256` printed by the
backup script with the rehearsed one before relying on this; a different digest is a different mapping.

Not rehearsed: running initialization against a legacy-generation index. By the code it only adds fields and
rewrites `_meta`; OpenSearch cannot remove mapping fields, so such an upgrade cannot be undone by rolling back
the binary. Restore the pre-upgrade index (snapshot or `_bulk` of the backup export) to undo it.

## 4. Backup first

`authority_upgrade_backup.py --out-root DIR [--runtime RUNTIME ...]` creates a new `0700` directory and, read-only,
exports documents, mapping, settings and counts of every authority and candidate index named by the service files,
copies unit files, drop-in directories, environment files and the Hermes default and profile bindings, records
`systemctl --user show` state and the installed `RECORD` digest of each runtime, then writes `CHECKLIST.json` and a
`MANIFEST.json` of SHA-256 digests. Exit status is 0 only when every check passed. The directory contains credentials:
keep it private.

## 5. Cutover and rollback shape

Cutover, one unit at a time (canary first): add one new highest-sorting drop-in that resets `WorkingDirectory=` and
`ExecStart=` to the new runtime with the unchanged flags of section 1, `systemctl --user daemon-reload`, restart,
confirm `ExecStart` and run `authority_upgrade_rehearsal.py smoke` (read-only: health, search, one `retention_only`
probe). Rollback: delete that drop-in, `daemon-reload`, restart. Existing drop-ins are never edited.

## 6. Observed behaviour changes and limits

* The new engine omits `protected_review` from `memory_health` unless it is true; the old engine reported an explicit `false`. The engine's own clients (old and new) and remote maintenance treat absence as false and passed; any other consumer that requires the key must be checked.
* The distribution version string did not change, so `--expect-version` guards cannot tell the builds apart; compare the `RECORD` digest.
* Not exercised: TLS and basic-auth to OpenSearch, the real embedding service, multi-node replication (replicas were set to 0 on the one-node fixture), Hermes host plugins, the UI and other installs that read the same indexes, and any traffic volume or latency. Fixture documents are a past snapshot, not the current index.
