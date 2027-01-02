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

## 7. Published SQLite wheel rehearsal (0.22.0)

This is a separate test of the released Native SQLite wheels, not the OpenSearch
service change described above. On Linux with CPython 3.14.9 and pip 26.2.2,
the following direct transitions passed using fictional data. No intermediate
release was needed for this fixture.

| From | To | Verified restore before switch | Reopen with previous runtime after a new write | Return to 0.22.0 |
| --- | --- | --- | --- | --- |
| 0.20.0 | 0.22.0 | Pass | Pass | Pass |
| 0.20.1 | 0.22.0 | Pass | Pass | Pass |
| 0.21.0 | 0.22.0 | Pass | Pass | Pass |

From a checkout with the test, stage the four public GitHub Release wheels
in a new private directory. The test does not fetch anything. It checks every
wheel against the [pinned digests](../tests/test_released_upgrade.py) before
installing any of them. The staging commands require GitHub CLI and GNU
coreutils (`sha256sum --ignore-missing`). Run the test on POSIX with a Python
interpreter whose pip supports `--python`.

```sh
set -eu
export PALIMPSEST_RELEASED_WHEELS="$(mktemp -d)"
for tag in v0.20.0 v0.20.1 v0.21.0 v0.22.0; do
  dir="$PALIMPSEST_RELEASED_WHEELS/$tag"
  mkdir -m 700 "$dir"
  gh release download "$tag" -R starhound/palimpsest-memory -D "$dir" \
    -p '*.whl' -p SHA256SUMS
  (cd "$dir" && sha256sum -c SHA256SUMS --ignore-missing)
done
python -B -m unittest tests.test_released_upgrade -v
```

A skipped test is not evidence. The test checks the installed version, import
origin and CLI startup independently in each environment. Each database has a
single synthetic owner and each subprocess exits before the next one starts.
The original runtime seeds a record and a bound working set. Its installed
`palimpsest-cli` leaves a second, synthetic item pending review. For each
starting version, the test uses two separate databases. Both policies keep
existing history and set retention to `no_capture`. With consent active,
approval and fresh capture must fail with `retention_no_capture`. With
consent revoked, both must fail with `consent_revoked`. This distinguishes
retention enforcement from revocation across all six scenarios.

An authenticated operator sets `degraded_read_only` before backup. Both CLI
versions reject an unauthenticated mode read, refuse to forget the source
record and still return its exact citation. The source database digest must
not change during the refused write.

A wrong-identity restore must fail without publishing a database. Both
runtimes read the separate restore with the original grant and exact
revision. Both installed CLIs authenticate and read the restore's desired
mode as `normal`, revision `0`, before the controlled deletion. The 0.22.0
CLI can forget the same record on that disposable copy,
and the old CLI confirms the deletion. The database backup does not carry
the source path's service-mode fence. Keep restores isolated and establish
their own write policy before use. Never promote this modified trial copy.

The 0.22.0 CLI checks the source fence before it restores normal write
access. Before and after the switch, on the restore and during rollback,
the CLI checks the original consent receipt and pending item, refuses its
approval and a new capture, and finds no pending content in ordinary recall.

The 0.22.0 process checks citations and the saved binding, revokes one reader,
checks a second reader independently, and forgets the original record. After
a new write, fresh processes running 0.22.0, the previous wheel, then 0.22.0
again check the same database identity, revoked grant, tombstone and new
citation. The backup database digest must not change.

The separate `test_restored_client_rollback` case starts from each older
wheel's backup and writes only to its isolated restore. The 0.22.0 CLI adds
and cites a new record, leaves an item pending, revokes capture and forgets
the original record. The installed runtime also revokes a reader. Fresh
0.22.0, previous-version and 0.22.0 processes must each read the new citation,
reject the revoked credential, see the tombstone and enforce the opt-out.
The test compares the original database, its sidecars and the backup files
with their pre-trial digests after each check. This exercises switching
clients on the **same modified restore**, not serving a stale backup.

**Rollback limits:** switching the runtime back on the current database kept
the post-switch write in this test. Restoring the pre-switch backup instead
would lose that write and undo later revocations and deletions. If an older
runtime cannot safely read the current schema or enforce policy, keep writers
fenced and reconcile later changes before serving a recovery copy. This test
covers the trusted local CLI and its SQLite capture policy, not concurrent
writer exclusion, protected review queues, Hermes opt-outs or rollback,
authenticated HTTP or OpenSearch.

### SQLite HTTP service restart and rollback

With the same four verified wheels staged above, run the separate loopback test:

```sh
python -B -m unittest -v tests.test_released_http_upgrade_v023
```

For each of 0.20.0, 0.20.1 and 0.21.0, the test starts the installed
`palimpsest-global` executable four times on one disposable SQLite file:

| Serving version | Required HTTP result |
| --- | --- |
| Previous | Write a synthetic record and read back its exact ID and content. |
| 0.22.0 | Read that record, write and read a second one, then forget the first. Verify the affected ID and its tombstone. |
| Previous | Read the second write and the first record's tombstone. |
| 0.22.0 | Confirm both results again after returning to the newer runtime. |

At each start, health must reject both a missing credential and a wrong one
with HTTP 401 before accepting the fixture credential. At each stop, the
child must exit cleanly and release its port. The test reads the database
identity after each stop and rejects a change. All three paths passed on
Linux. This tests sequential service replacement, not a lock against a
second writer. It does not restore a backup, test a remote deployment or
exercise Hermes provider rollback.

## 8. Published OpenSearch wheel rehearsal (0.22.0)

The three direct upgrades below needed no intermediate release or mapping
change on a disposable OpenSearch 3.9.0 node. Each row used a new index
created from the starting wheel's mapping. The test ran one process at a
time, with a synthetic two-dimensional embedder and zero replicas.

| Starting wheel | Read with both wheels | Write and forget with 0.22.0 | Reopen with starting wheel | Return to 0.22.0 and read forget receipt |
| --- | --- | --- | --- | --- |
| 0.20.0 | Pass | Pass | Pass | Pass |
| 0.20.1 | Pass | Pass | Pass | Pass |
| 0.21.0 | Pass | Pass | Pass | Pass |

Stage the four wheels as in section 7. Use a private test environment with
pip and the project's MCP and HTTP test dependencies. Set the directory
below to an unpacked, checksum-verified stock OpenSearch 3.9.0 distribution
with the bundled JDK, not a running installation. Run as an unprivileged
user on an isolated test host. The test uses plain HTTP on loopback. Other
local users or processes must not be able to interfere with the fixture.

```sh
set -eu
: "${PALIMPSEST_RELEASED_WHEELS:?stage the published wheels first}"
: "${PALIMPSEST_UPGRADE_OS_HOME:?set the verified disposable distribution directory}"
export PALIMPSEST_RELEASED_WHEELS PALIMPSEST_UPGRADE_OS_HOME
python -B -m unittest -v tests.test_released_opensearch_upgrade
```

Require the live test to run without skips. The launcher starts its own
single-node child with a fresh private data directory and checks the
listener's process ID, version, name and cluster UUID. It refuses the old
external port and UUID settings. The UUID checks are preflight checks,
not atomic conditions on later requests. Cleanup therefore never deletes
indices over HTTP. The launcher removes the private node directory only
after it confirms the child has exited. If shutdown cannot be confirmed,
keep the reported path isolated. Check the process and listener before
removing that directory. Never clean up a replacement endpoint by index
name.

Each wheel's client authenticated to its own in-process MCP app. OpenSearch
ran as a separate process. Both runtimes read the new record at revision 1
and the deletion marker at revision 2. The final 0.22.0 process also read
the original forget receipt. The test checks cluster and index UUIDs and the
mapping digest across the switch. It does not prove that an older writer can
safely mutate the newer data. It does not exercise a backup restore, service
restart, mixed-version client and server, or the production writer fence.
