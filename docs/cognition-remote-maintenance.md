# Remote authority maintenance for a multi-profile Hermes deployment

Code: `palimpsest/domains/cognition/remote_maintenance.py` (alias
`palimpsest.cognition_remote_maintenance`). Tests:
`python -m unittest tests.test_cognition_remote_maintenance -v`.

The [lifecycle engine](cognition-lifecycle.md) could only observe captures made through an
in-process `OpenSearchCandidateService`. A Hermes profile writes through the remote OpenSearch
authority's MCP tools, so nothing observed those captures and nothing ran maintenance against
that authority. This adds the missing path. It adds no automatic capture, no approval, no
enrollment and no credential beyond the two the operator already owns per profile.

## What runs, per profile

Each profile is one scope: its own authority endpoint, namespace, workspace, credentials and
private state directory (`<state-root>/<profile>/`, mode `0700`). Nothing is shared. A profile's
state directory is pinned to its scope identity and refuses to serve another one
(`state_scope_mismatch`). One profile's outage, missing credential or denied credential never
stops another.

One `tick` per profile does, only as its policy allows:

| Step | Switch | Effect |
| --- | --- | --- |
| Recheck | `recheck` | Exact two-snapshot verification of **operator-bound** working sets against the authority. A forgotten, corrected, superseded or expired pin invalidates the set permanently. An outage or rejected credential invalidates nothing. |
| Materialize | `practice` | Evidence-pinned `cognition-procedure-v1` / `cognition-outcome-v1` records only. |
| Review | `adjudicate` | **Evaluation only.** Walks the authority's pending queue, writes a content-free verdict to the private ledger, changes nothing remote. |
| Commit | `approve_unique`, `consolidate_duplicates` | Separate switches; each needs `adjudicate` and an explicit `personal_owner`. Only that owner's candidates are covered. |

Bound sets come only from the operator's confirmed `bind`; a tick never creates one.

### Candidate capture, restart and replay

Capture happens in the remote authority, so there is no hook to call. The tick lists the pending
queue with a durable cursor (`max_items` per tick), so a restart resumes at the same place. A
review ledger (`review_ttl_s`, default one day, 60 s to 30 d) keeps an unchanged candidate from
being re-reviewed until it ages out, changes revision, or the policy changes.

A commit writes an **intent** (candidate, revision, action, policy digest, content digest) to the
private state *before* the remote call and an outcome after. Recorded-but-unfinished intents are
finished first on the next tick, ahead of new work and the cursor, using the same deterministic
request ids, so an interrupted commit completes once and a replay changes nothing. An authority
that answered and refused (revoked or paused consent, candidate already decided) leaves the
intent open, reports `held: refused_by_authority`, and rests for the ledger window; an outage is
reported as an error and retried on the next tick.

Evaluation is exact and rule-based (normalized text, the documented first-person preference frame,
fixed negation templates). Embedding similarity never decides a duplicate or conflict. Conflicts,
unverifiable provenance (`provenance_invalid`), an incomplete scan and anything already decided
are held for a human. A commit goes through the authority's existing `candidate_approve` /
`candidate_reject`, so consent is checked by the authority at commit time. The authority embeds the
approved content itself when it writes the memory; the maintenance process never supplies a vector.
`candidate_approve` now also returns a `vector_receipt` (model, dimension, vector digest,
`computed_at_commit`) read back from the committed row; the receipt is kept in the intent outcome.
If the authority cannot prove it, the outcome is recorded with `vector: null` and the tick reports
`vector_unverified` rather than inventing one.

### Protected review is never touched

When the authority reports `protected_review`, the maintenance credential neither lists, inspects,
approves nor rejects anything: the tick reports `held: protected_review` and the independent
reviewer/proposer flow is unchanged. The maintenance credential is an ordinary write credential
(never a reviewer capability). `candidate_inspect` on a non-protected authority gains a
content-free `provenance` object (owner, queue record time, automatic-capture consent version,
whether the stored source turn still verifies); the protected tool surface is unchanged.

### No synthetic time

A remote authority stamps an un-dated record's `valid_from` with its own write instant. That is
not an event time, so remote scopes refuse `timeline`, `episodes`, `transitions` and `prefetch` in
the deployment file, and the engine ignores remote validity times even if built by hand (those
stages record `skipped:no_stored_time`). Native sources keep their stored times.

A failed inspect alone never proves deletion. After a refusal, recheck requires an authenticated,
body-free `memory_inspect` retention check for that exact ID. Only an explicit negative response
can establish absence. An older authority without this option, a failed read or a denied credential
leaves the set intact and reports `unavailable`.

## Deployment file

A private (`0600`, owned by the operator, not a link) JSON file. It holds environment variable
**names**, never values, endpoints are loopback-only, and unknown keys are refused.

```json
{
  "version": "cognition-remote-maintenance-v1",
  "scopes": [
    {
      "profile": "work",
      "endpoint": "http://127.0.0.1:15301/mcp",
      "namespace": "team",
      "workspace": "work",
      "read_token_env": "PAL_COG_WORK_READ",
      "write_token_env": "PAL_COG_WORK_WRITE",
      "review_ttl_s": 86400,
      "policy": {
        "authorized_by": "operator-name",
        "recheck": true,
        "adjudicate": true,
        "interval_s": 300,
        "max_items": 8
      }
    }
  ]
}
```

Refused: duplicate profile names, two profiles with one namespace and workspace, a credential
variable used twice (including read as write), a non-loopback endpoint, time-ordered features,
commit switches without `adjudicate` and `personal_owner`, and `adjudicate` without
`write_token_env`. A profile with no `policy` does nothing but report status. Up to 32 profiles.
`write_token_env` is optional; without the variable at run time, rechecks still run and review
reports `credential_missing` (status `degraded`).

Token rotation changes a source's scope digest, so existing working sets report `scope_mismatch`:
forget and bind again after a rotation.

## Commands

`python -m palimpsest.domains.cognition.remote_maintenance COMMAND --deployment FILE --state-root DIR`
(no console script is registered: the dependency lock fingerprints `pyproject.toml`).

| Command | Purpose |
| --- | --- |
| `validate` | Parse the file; print profile names. No network, no credentials read. |
| `status [--probe]` | Sanitized per-profile status from local state; `--probe` adds one authority health read. |
| `tick` | One pass over every profile (or each `--profile`). Exit 1 when any profile is degraded. |
| `run --max-ticks N` | Repeat `tick`, sleeping `min(interval, 60)` s between passes. |
| `bind --profile P --confirm` | JSON on stdin: `set_id`, `ids`, `request_id`, optional `selection`. Pins exact revisions. |
| `forget --profile P --confirm` | JSON on stdin: `set_id`, `request_id`. |

`bind` and `forget` refuse without `--confirm` and without exactly one `--profile`. Output of
`tick` and `status` is booleans, counts and fixed codes: no endpoint, token, variable value, set
name, candidate or memory id, or content. Failures print a fixed message; paths and inputs are not
echoed.

## Deployment steps (one or more profiles)

1. Verify that each authority supports the `candidate_inspect` and `candidate_approve` fields above.
   For the optional [maintenance operator](cognition-maintenance-operator.md), use its separate scope map.
2. Per profile, provision a dedicated read credential and a dedicated **write** credential for the
   maintenance process (not the profile's capture credential, never a reviewer capability).
3. Export the dedicated credential values in the maintenance service's environment under distinct names.
   Do not place them in the deployment file, a unit file's world-readable section or any model
   configuration.
4. Write the deployment file (`chmod 600`) with one scope per profile. Start with policies that set
   only `recheck` and `adjudicate`.
5. `python -m palimpsest.domains.cognition.remote_maintenance validate --deployment F --state-root R`
   then `status --probe`; confirm each profile shows `reachable`, `write_credential: accepted` and
   `protected_review` as expected.
6. Bind the working sets you want maintained, one confirmed command each.
7. Schedule `tick` (or a supervised `run`) at the shortest policy interval. Watch `status`.
8. After a review period, and only per profile, add `approve_unique` and/or
   `consolidate_duplicates` with the profile's capture principal as `personal_owner` and
   `authorized_by` naming yourself. Remove them (or set `expires_at`) to stop auto-commit.

Not covered: captures made by another process are found at the next tick, not instantly; a mixed
deployment where only some candidates are protected is treated by the deployment-level flag; no
evidence here shows model-visible benefit or production latency.
