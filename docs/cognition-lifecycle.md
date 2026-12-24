# Cognition lifecycle: durable working sets and incremental maintenance

Code: `palimpsest/domains/cognition/engine_lifecycle.py` (import alias
`palimpsest.cognition_lifecycle`), `palimpsest/domains/review/candidate_adjudication.py`
(`palimpsest.candidate_adjudication`), `adapters/cognition_lifecycle_mcp.py`.
Tests: `python -m unittest tests.test_cognition_engine_lifecycle tests.test_candidate_adjudication tests.test_cognition_host_hooks -v`.

This extends [opt-in cognition](site/cognition.md). It adds no automatic capture, no
implicit consent and no source write.

## Working sets

A working set is an explicit, exact pin of 1-32 `(id, revision)` references. It stores
references only, never content, and is keyed by a caller-chosen name inside one source
scope (namespace, workspace and credential).

| Operation | Contract |
| --- | --- |
| `bind(set_id, ids, confirm=True, request_id, selection=None)` | Needs literal `confirm=True`. Two consecutive snapshots must agree. Never overwrites: bind over an existing set conflicts; after `forget` a new generation may be bound. A replay of the same request id reports stored state without reading the source; a forgotten generation's request id cannot resurrect it. |
| `output(set_id)` | Content only when two consecutive exact snapshots match every pin. Otherwise no items. |
| `recheck(set_id)` | Same verification without content. Two agreeing snapshots showing a missing or changed pin **invalidate** the set permanently: refs are cleared (only truncated id digests and reasons remain) and nothing re-pins. Outage, authentication failure or read skew reports `unavailable` and invalidates nothing. A different source scope reports `scope_mismatch`. |
| `forget(set_id, confirm=True, request_id)` | Clears refs and the local schedule; idempotent. |
| `status(set_id)` | Stored state only. |

Records live in `SQLiteWorkingSets` (private `0700` directory, `0600` file) or
`OpenSearchWorkingSets` (pending scoped CAS aggregates on a dedicated index; the set
name is hashed into the resource id; never `reviewed`). Scheduling state (due time,
failure backoff, cursors, hook queue, ref index) is always local SQLite.

## Maintenance policy

`Engine.tick()` does nothing without an active `MaintenancePolicy` naming
`authorized_by`. Each switch is separate and defaults off: `recheck`, `adjudicate`,
`approve_unique`, `consolidate_duplicates`. Commit switches require `adjudicate` and an
explicit `personal_owner`. `max_items` (1-64) bounds work per tick; `interval_s` spaces
checks; failures back off exponentially to one day; `expires_at` ends authority.
Load from a private `0600` JSON file with `MaintenancePolicy.from_file`; unknown keys
refuse. A failing set or candidate is reported by error class only and never stops
the rest. Sets owned by a different source scope are not selected.

## Candidate adjudication

`CandidateAdjudicator.evaluate` is read-only and returns provenance (verified source
turn, owner, automatic-capture consent version), exact duplicates and conflicts.
Duplicates are normalized-text or documented preference-frame matches; conflicts are
fixed negation templates. **Embedding similarity is never consulted** and never merges
or decides anything. Conflicts are held for a human.

`adjudicate(candidate_id, PersonalPolicy)` may, only for candidates captured by the
policy's `personal_owner`:

- approve a unique candidate (`approve_unique`) through the existing
  `approve_authoritative` path, then verify the authority row carries its own unit
  vector from the committed content (receipt: model, dimension, vector digest);
- reject an exact repeat of an existing memory or earlier candidate
  (`consolidate_duplicates`), recording what it repeats.

A durable `adjudication-*` aggregate records the intent before any change and the
outcome after, so an interrupted run resumes without a second memory. Candidates under
a deployment with protected review, or with an existing protected claim/effect, are
never touched.

## Materialization (derived cognition)

With a `Materializer` and policy flags `timeline`, `episodes`, `practice`, `transitions`,
`prefetch` (all off by default; transitions and prefetch need `timeline` or `episodes`),
`tick` derives state from a bound set's own exactly verified records, a bounded
`max_items` records per pass per set, fairly across sets:

- **timeline**: one fact `rec:<id>` per record, valid from the source's stored
  `t_valid` (else `created_at`) to its `t_invalid`.
- **episodes**: one event per record in episode `set:<set_id>` (deterministic event id),
  then `rebuild`.
- **practice**: only records whose whole content is a `cognition-procedure-v1` or
  `cognition-outcome-v1` JSON document. Evidence is cited as `ref_ids` and must be pinned
  in the same set; revisions are attached from the verified pins. Free text never becomes a
  procedure. Outcomes wait until procedures are done.
- **transitions**: each consecutive pair in stored-time order, written only after every
  timed record is applied (adjacency before that could be false).
- **prefetch**: asks the router for predictions from the latest record and calls the host's
  `warm` callback. Needs the explicit callback and `prefetch_min_support` (>= 2) real
  observations; a single set's own chain never reaches it.

A record with no stored time gets no timeline, event or transition (ledgered as
`skipped:no_stored_time`). Authority sources expose no times, so only practice runs there.

Derived state lives in one private file per set (`mat-<hash>.db`) next to `engine.db`,
bound to the set id, generation and source scope. A `(record, revision, stage)` ledger makes
passes resumable after a crash and replays no-ops; each pass is one transaction. Invalidation
(revision change, forget, revocation, expiry), explicit `forget` and a new bind delete the file;
`tick` also sweeps files of sets that are no longer registered. `Engine.derived(set_id)` returns
ledger counts only, after an exact verification.

## Host wiring (operator-provisioned)

`LifecycleHost(engine)` is built by operator code that already owns the `Engine`; MCP tools cannot
enable, configure or attach any of it, and policy comes only from the engine's `MaintenancePolicy`.
Construction enrolls nothing. The operator names each object explicitly:

- `attach_store(store)` (`Hooks.install`) wraps that one writable native `Store` instance's `forget`
  and `correct` (instance attributes only; no class patch). The Store must be writable, and in the
  engine source's namespace, workspace and database file; a read-only Store, another scope or another
  database is refused with `PermissionError`, as is any non-native source. Only a call that returned
  is reported: the id, plus every id a cascading `forget` affected. The Store call's result and
  exceptions are unchanged and a failing hook is swallowed (the periodic recheck still finds the
  change). A second install through the same `Hooks` is refused.
- `attach_candidates(service)` (`Hooks.install_candidates`) registers an observer on that one
  `OpenSearchCandidateService` instance (`add_capture_observer`). It needs an engine adjudicator and a
  service in the same namespace and workspace as the source and the adjudicator. A `capture` or
  `capture_automatic` that passed the service's own consent admission and fully committed reports its
  candidate ids as `candidate_captured`; events naming another scope or a malformed id are dropped.
  Refused, paused, revoked, stale-consent and failed captures report nothing, and a replay re-reports
  an id that the queue already holds (queueing is idempotent). Reporting only queues an id; whether
  anything is evaluated or committed is still the policy's `adjudicate`, `approve_unique` and
  `personal_owner`.
- `close()` (also the context manager) removes exactly what the host attached, newest first,
  idempotently. A wrapper someone else added on top is left in place and becomes an inert pass-through;
  a wrapper that was on the instance before is restored.

Thread ownership: the engine's private SQLite state belongs to the thread that built it. A hook that
fires on another thread (a Store caller, a capture worker) only appends to a bounded, locked inbox;
`tick` (also `Engine.drain`) on the owning thread applies it, before the policy check, which makes it
bookkeeping only. `LifecycleHost.tick` from another thread raises. If the inbox overflows (4096) every
set is made due rather than dropping work. A crash loses the inbox, never the pins: the periodic
recheck covers it.

Limits: hooks see only changes made through the wrapped Store instance in this process. A different
process, another Store instance or a direct database edit is found by the periodic recheck, not by a
hook. Automatic capture through the remote authority/Hermes plugin path is not observed by these hooks;
see [remote authority maintenance](cognition-remote-maintenance.md) for the polling, per-scope path.

## Command

`python -m palimpsest.domains.cognition.engine_lifecycle <bind|status|recheck|output|derived|forget|tick|run>
--native DB | --authority URL --namespace N --workspace W --state PRIVATE_DIR
[--policy FILE] [--confirm]` with a JSON object on stdin and
`PALIMPSEST_COGNITION_TOKEN` in the environment (no console script is registered: the
dependency lock fingerprints pyproject). `run --max-ticks N` repeats `tick`.
