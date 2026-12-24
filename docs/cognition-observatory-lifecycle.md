# Observatory: private working-set lifecycle management

Code: `adapters/cognition_http.py` (`Lifecycle`, `lifecycle_request`), `adapters/local_ui.py`
(`Viewer(cognition_lifecycle=...)`, `--cognition-state`, `--cognition-policy`),
`adapters/cognition_ui.html`, `adapters/local_ui_assets/cognition.js`.
Tests: `python -m unittest tests.test_cognition_observatory_lifecycle -v`
(set `PALIMPSEST_COGNITION_CHROME` to include the Chromium flows).

This puts the [working-set lifecycle](cognition-lifecycle.md) in front of the operator on
the `/cognition` page. It adds no capture, no consent and no source write, and it calls
only the existing `Engine`, `State`, `SQLiteWorkingSets`, `Materializer` and
`CandidateAdjudicator` APIs.

## Who can use it

Only the private local dashboard with a separate management login. The same preconditions as
the existing sidecar binding apply: `cognition_store` plus `admin_backend`, loopback listener,
no public origin, no OIDC. `Viewer` refuses `cognition_lifecycle` without them. Every
`lifecycle.*` action additionally needs:

- an unexpired management lease on the browser session (a public or read-only session gets
  `403`, regardless of arguments or Origin; the page hides the section and `status` reports
  `lifecycle: false`);
- the exact `Origin` of the dashboard;
- the management credential still authenticates, still has role `admin` for the store's
  workspace, and no protected-review trust domain exists in the store.

That admission is rechecked before the engine is opened, before a mutation commits, and again
after the work is done. If any check fails, or the result cannot be serialised, the reply is
`{"status":"selection_unavailable"}` (HTTP 401 when the session itself is gone) with no state.
Logout, lease expiry, role loss or credential revocation while a request is in flight therefore
discards its result. Engine, storage and scope errors fail closed the same way (a revision or
name conflict reports `conflict`).

## Wiring (operator only)

```
python -m adapters.local_ui ... --cognition-db PERSONAL.db \
    --cognition-state PRIVATE_DIR [--cognition-policy PRIVATE_POLICY.json]
```

`PRIVATE_DIR` is the engine's mode-0700 state directory. The policy is a 0600 operator-owned
`MaintenancePolicy` file; without it maintenance can never run. A candidate adjudicator
(needs the OpenSearch candidate service) can only be passed programmatically through
`Lifecycle(state_dir, policy, adjudicator)`. Nothing in this wiring is accepted from a browser.

## Actions

All are `POST /api/cognition`. Each engine call runs on a request-local engine so SQLite state
stays on the handler thread, and lifecycle requests are serialised.

| Action | Args | Effect |
| --- | --- | --- |
| `lifecycle.status` | none | Stored working sets of **this scope only** (records owned by another scope are never listed), their stored schedule (`last_status`, `last_checked`, `next_due`, `failures`), the policy summary, queue size and scheduler resume markers. No source contact. |
| `lifecycle.history` | none | Recorded candidate decisions: one entry per existing `adjudication-*` aggregate (action, authorized_by, policy version, outcome or "intent recorded, no outcome", duplicate target, vector model and dimension). Candidates without a record are absent. No candidate content. `not_configured` without an adjudicator, `scope_mismatch` when its scope differs from the store. Bounded to about 100 candidates (`truncated`). |
| `lifecycle.bind` | `handle`, `set_id`, `request_id`, `confirm: true` | Pins the exact revisions of a preview that this browser session has previewed **and** reviewed, after revalidating them. Never overwrites; a replay with the same `request_id` reports stored truth. A changed revision yields `selection_changed`. |
| `lifecycle.recheck` | `set_id`, `confirm: true` | Engine two-snapshot recheck. Changed or revoked evidence permanently invalidates the set (digests and reasons remain). Outage reports `unavailable` and invalidates nothing. |
| `lifecycle.forget` | `set_id`, `request_id`, `confirm: true` | Forgets the set and purges its derived state. |
| `lifecycle.tick` | `confirm: true` | One bounded engine maintenance pass under the operator's policy; `{"status":"disabled"}` without an active policy. |

`confirm` must be the JSON literal `true`; unknown or extra arguments and set/request names that
fail the engine's name pattern are refused before any state is created. The browser adds a checkbox
or a confirmation dialog for each mutation and never binds from a preview, a status poll or page load.

## What is and is not shown

Shown only because it is recorded: working-set records, the scheduler's per-set check results,
adjudication intent and outcome records. **Not** shown, because the engine does not store it: a
history of past maintenance passes (the result of an explicit `lifecycle.tick` appears only in
its own reply and the page notice) and any history of cognition consolidation or derivation
beyond what those records contain. The page says so rather than synthesising entries.

## Limitations

- A lifecycle working set is separate from the existing single sidecar binding (`bind`):
  pinning one does not create or change the other.
- Mutations are authorised under the host lock that logout also takes, so a logout cannot
  interleave with a commit. A management credential revoked in the very instant between the
  final admission check and the response can still leave a committed change; the response
  is discarded and the next request is refused.
- The adapter uses the bridge's `_receipt`, `_current`, `_operator` and `_same_writer` helpers
  to reuse its handle, revalidation and writer-reservation rules. Their signatures are
  therefore part of this adapter's contract.
- The adjudicator reads existing aggregates through `service.list` and the adjudicator's
  `_record`; large histories are truncated rather than paged to the browser.
