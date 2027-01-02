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
`_settings.json`, `_search.json`). Use a fresh disposable cluster for each run. The rehearsal refuses to reuse
an existing default index. It checks every restored ID and JSON source against the snapshot in batches of up to
500 before initialization, then checks the original documents again after initialization and each serving phase.
The digest covers ID/source pairs in snapshot order; compare it only within the same rehearsal.

The sequence for the restored default scope and a synthetic profile scope:

1. the old engine's `--initialize-authority` runs once (creates the candidate and profile indexes; verifies the restored index);
2. old engine serves: health (read and write), browse, search, remember, inspect, `retention_only` (must be refused), candidate capture and list, forget, forgotten record hidden;
3. new engine serves the same index with the production flags: the same suite, now with `retention_only` retained then not retained; an old client library also runs the suite against the new server; a read-only `smoke` probe runs;
4. new remote-maintenance tooling binds working sets and rechecks after a forget, against the old authority and the new one;
5. old engine serves the same index again and the suite passes (records, tombstones and candidates written by the new engine are read correctly);
6. after every serve phase the mapping digest, the settings and a digest of every originally restored document are unchanged;
7. the new engine's `--initialize-authority` runs on a copy of the restored index, then the old engine serves that copy.

The three serving verdicts check both scopes independently. The new-server phase also requires the
compatibility client and the read-only smoke probe in each scope. A failed serving verdict produces a
nonzero exit after the report is written. These verdicts do not certify maintenance, the separate copy
experiment or production readiness. Inspect those results separately. The legacy phases expect the
specific baseline contract above, not an arbitrary pair of versions.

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
identity after each stop and rejects a change. All three paths passed on Linux.

The published executables alone did not exclude a second process in the
contention probe. The rehearsal therefore starts each service through
`scripts/rehearse_sqlite_http.py` in the same private fixture directory. The
launcher takes an exclusive, nonblocking directory lock and passes its descriptor
to the released process across `exec`. Only the first launch may create the
fixture. On subsequent starts it checks the database ID read-only before `exec`.
A competing launcher must exit 75 while the server runs. After shutdown, a
wrong ID must exit 65 and the correct ID must allow the next server to start.

This proves cooperation between these launchers only. A direct executable or
another writer can bypass the lock. Do not use the rehearsal launcher for live
cutover. It does not restore a backup, test a remote deployment or exercise
Hermes provider rollback.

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

## 9. Published provider rollback and private chat compatibility

Treat the service, CLI and Hermes provider as separate installations. A successful
CLI upgrade does not identify the process serving HTTP or the code loaded in chat.
Keep the following evidence in the private rehearsal record. Publish only versions,
checksums, host revisions and aggregate results.

| Component | What to check before and after a switch |
| --- | --- |
| Service | Match the listener to the service PID, launch command and runtime directory. Check the installed adapter origin, authenticated health and a known record. A new interpreter in the same directory cannot prove a running process reloaded. |
| CLI | Resolve the launcher actually on PATH and its interpreter. Verify the distribution version and package origin in that interpreter, then read a known citation through the launcher. |
| Hermes | Check the running profile and the loaded provider and store module origins. Compare their files with the selected wheel or managed bundle. Start a fresh host and exercise the provider, not a standalone CLI import. |

If a local patch, shadow import, extra module or unsupported host prevents a match,
stop the stock upgrade. Preserve the existing files and profile settings for review.
Do not overwrite local edits or assume equal version strings mean identical code.

### Wheel identities and rollback results

These SHA-256 values identify the published `palimpsest_memory-VERSION-py3-none-any.whl`
files staged in section 7. They are not digests of local builds or installed `RECORD` files.

| Version | Wheel SHA-256 |
| --- | --- |
| 0.20.0 | `f45ffd131c16c81f387a7bd54f3c8d9f101ebb6eab12e0efd2449907f3507a61` |
| 0.20.1 | `e896c1c267f233270e361f2b94742b881378a802b7eafacf8fd4f6d4d04babf5` |
| 0.21.0 | `554c444b9460d7df83c22891debec292004443916a49604ac9807cc8b9097d28` |
| 0.22.0 | `493a1b27c52cd3d1c3314c8516824cdf087a13def878aacf70da8a051b4227b9` |

Each row below passed on both Hermes revisions listed in the command. The provider
used ordinary `memory_inspect` and prefetch, not private-turn admission. Each baseline
had its own virtual environment. One synthetic profile and one loopback MCP authority
stayed in place across all three baselines **per host invocation**. The server used an
in-memory OpenSearch fixture, not a vendor cluster.

| Initial read | Upgrade and read | Roll back provider only | Return and read |
| --- | --- | --- | --- |
| 0.20.0 | 0.22.0 | 0.20.0 | 0.22.0 |
| 0.20.1 | 0.22.0 | 0.20.1 | 0.22.0 |
| 0.21.0 | 0.22.0 | 0.21.0 | 0.22.0 |

All 24 fresh provider processes returned the expected record. Each switch checked
provider files against the wheel, including removal of newer files on downgrade.
Configuration and reader credential bytes stayed unchanged and owner-private. No
intermediate provider release was needed for these reads. This does not test changes
to a managed catalog installation or concurrent writes. For post-switch writes and
deletion markers, see the separate SQLite service and OpenSearch rehearsals above.

### Reproduce on isolated profiles

Use the section 7 wheels, a local Hermes Git repository containing both commits, a
private scratch directory and a separate dependency site for the host. The runner
needs the MCP 1.x test dependencies (tested with 1.30.0); relay checks also require
pytest and pytest-asyncio on the host dependency path. Do not point HOME or HERMES_HOME
at a real profile. Run from the repository root. A missing fixture or skipped test
is not a passing result.

```sh
set -eu
: "${PALIMPSEST_RELEASED_WHEELS:?stage the four wheels first}"
: "${PALIMPSEST_HERMES_ADMISSION_SOURCE:?set the local Hermes Git repository}"
: "${PALIMPSEST_ADMISSION_SITE:?set the isolated host dependency directory}"
: "${TMPDIR:?set a private scratch directory}"
export PALIMPSEST_RELEASED_WHEELS PALIMPSEST_HERMES_ADMISSION_SOURCE
export PALIMPSEST_ADMISSION_SITE TMPDIR
for host in 064c0c9df2d1df27a813b5978bcd11fd757dcb2d 4f19896848cf7d09d934ec99c12f1c2e6c7de6ec; do
  export PALIMPSEST_ADMISSION_HOST_COMMIT="$host"
  PALIMPSEST_ADMISSION_RELAY=0 python -B -m unittest -v tests.test_released_provider_rollback_v023
  for relay in 0 1; do
    PALIMPSEST_ADMISSION_RELAY="$relay" python -B -m unittest -v tests.test_installed_hermes_admission_v023
  done
done
```

The private-turn suite at `174d7d8` tested 0.21.0, its upgrade to 0.22.0 and a clean
0.22.0 install. Both hosts accepted direct owner turns. `064c0c9d` also exercised
session relay and reconnect; `4f198968` exercised the dashboard ticket and queued
submission. The separate restart case reopened the persisted grant for direct turns
and refused mismatched and absent grants. The 153 successful executions comprised
141 installed acceptance checks and 12 separate direct restart checks. They do not
establish relayed restart, an authority restart, or 0.20.x private-turn support.

## 10. Project history on an installed 0.23.0 candidate

Use a private scratch directory, the isolated host dependencies and the local
Hermes Git source described above. This separate replay needs only the candidate.
Set `PALIMPSEST_RELEASED_WHEELS` to an absolute directory containing
`v0.23.0/palimpsest_memory-0.23.0-py3-none-any.whl`. Pin its lowercase SHA-256
from the trusted candidate build output, not from an unchecked download.
Run from the project root with the test dependencies and an isolated HOME.

```sh
set -eu
: "${PALIMPSEST_HISTORY_SHA256:?set the approved candidate digest}"
export PALIMPSEST_HISTORY_SHA256 PALIMPSEST_RELEASED_WHEELS TMPDIR
export PALIMPSEST_HERMES_ADMISSION_SOURCE PALIMPSEST_ADMISSION_SITE
for host in 064c0c9df2d1df27a813b5978bcd11fd757dcb2d 4f19896848cf7d09d934ec99c12f1c2e6c7de6ec; do
  PALIMPSEST_ADMISSION_HOST_COMMIT="$host" python -B -m tests.installed_project_history_v023
done
```

Each row asks “What did we decide about this project, why, and what changed since?”
through a fresh host process. The probe submits that text as the prompt, passes
both tool results through the host's active-model text conversion and tool-message
builder, and checks that the tool role, name and exact payload survive. It scores
the resulting JSON and checks that the tool description distinguishes superseded
citations from current facts. These are synthetic tool results, not a model answer,
a rendered dashboard, a live OpenSearch cluster or a queue/relay transport test.

| Case | Current records | Superseded records | Interpretation |
| --- | ---: | ---: | --- |
| Project grant without history | 3 | 0 | Original decision unverified |
| Explicit previous-revision grant | 3 | 1 | Original, rationale, correction and change supported |
| Restart with the same grant file | 3 | 1 | Same evidence without renewing permission |
| Unrelated project label | 0 | 0 | No archive claims |
| Rationale withdrawn | 2 | 1 | Withhold the reason, including in summaries |
| Separate workspace and authority | 0 | 0 | No archive claims |

The host returns read-only data. Treat all retrieved text as untrusted. Distinguish
`historical_evidence` from current `evidence`: the February 14, 2025 decision was
superseded on August 3, 2025. Cite the returned ID and authority revision, not the
fixture's short revision label. The replay checks the exact text, dates and revisions
against retained snapshots. The JSON transcript lists only the phase, counts,
missing expected claim types and verified fixture aliases in claim order, such as
`historical:ns-001@r1:2025-02-14`. Aliases are not authority citations. The
withdrawn case omits the rationale from its expected claims, so `missing: []`
there means all remaining claims were supported, not that the reason was found.
The verification line identifies the wheel and host build.

### Candidate-only admission and restart checks

With the same exported inputs, use `--admission` instead of the history replay.
This tests clean installs only. It neither installs earlier versions nor proves an
upgrade, a production rollout or an authority restart.

```sh
set -eu
for host in 064c0c9df2d1df27a813b5978bcd11fd757dcb2d 4f19896848cf7d09d934ec99c12f1c2e6c7de6ec; do
  export PALIMPSEST_ADMISSION_HOST_COMMIT="$host"
  for relay in 0 1; do
    PALIMPSEST_ADMISSION_RELAY="$relay" python -B -m tests.installed_project_history_v023 --admission
  done
done
```

Each candidate run also requires nine direct-turn grant and revocation checks.
They cover invalid grants, credential rotation, changes to the owner or socket
while reading evidence, and calls after the turn ends. Enabling relay does not
turn these direct checks into transport tests.

Each run requires four distinct direct host processes: two authorized reads of
the same exact revision, a stale grant and a revoked grant. With relay enabled,
a fifth process must report `session-relay` on `064c0c9d` or `dashboard-queue`
on `4f198968`. It must return the original witness and refuse the missing grant
without authority traffic. A direct-only run cannot stand in for either transport.
