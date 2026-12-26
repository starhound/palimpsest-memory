# Unattended cognition maintenance for the nine local profiles

Code: `palimpsest/domains/cognition/maintenance_operator.py` (alias
`palimpsest.cognition_maintenance_operator`). Units: `deploy/systemd/user/palimpsest-cognition-maintenance*`.
Tests: `python -m unittest tests.test_cognition_maintenance_operator -v`.

This is the operator layer over [remote authority maintenance](cognition-remote-maintenance.md), which
still owns the engine, the review ledger and the commit intents. The owner has authorized unattended
**personal-policy** maintenance for exactly these profiles: `default astra claude dsflash gemini luna
opencode sol terra`, namespace `hermes-vm/<profile>` (workspace `vm-<profile>`, `vm-local` for `default`,
loopback ports 15302 and 15311 to 15318). Nothing else is in scope, and nothing in this package is
installed, enabled or started by the repository.

## What a pass does

For each profile, in isolation (own deployment file, lock, state directory, credentials, health record):

1. Refuse if the file is invalid, names a scope outside the nine (`scope_not_authorized`), or its
   policy is absent, unbounded, expired or out of bounds. Nothing is read from the authority.
2. Hold (`held`, no authority call) while a pre-cutover request for the profile is pending.
3. Take a non-blocking per-profile `flock`; a second instance reports `locked` and leaves the profile alone.
4. Read authority health with the read credential. An outage is a failure that changes nothing. A
   `protected_review` authority is **held** (`protected_scope_refused`): no list, inspect, approve,
   reject or recheck is issued, so protected review and any scope with `protected_review_grants` stay
   untouched.
5. Run the merged `tick_scope`: `recheck` of operator-bound sets (a forgotten or corrected pin
   invalidates the set permanently, an outage invalidates nothing), `adjudicate` with `approve_unique`
   (a unique candidate from `personal_owner` is approved) and `consolidate_duplicates` (an exact duplicate
   of a memory or an earlier candidate is rejected as a duplicate, never promoted), and `practice`
   (evidence-pinned procedure and outcome records). Conflicts, unverifiable provenance, candidates of any
   other owner and incomplete scans are held for a human. Time-ordered derivations stay refused for
   remote scopes.
6. Write a content-free health record (`health/<profile>.json`, 0600).

One profile's outage, denied or missing credential, corrupt file or expired policy never stops another.
Restarting, even concurrently, cannot commit twice: the lock serializes a profile, and every commit is
an intent written before the remote call and replayed with deterministic request ids.

## Policy and renewal

`generate` writes `<root>/profiles/<profile>.json` (0600, directories 0700), `manifest.json` and
`maintenance.env.example` (variable names only, commented). The policy it writes:

| Field | Value |
| --- | --- |
| `authorized_by` | the owner's name (required; there is no default) |
| `personal_owner` | the capture principal whose candidates are covered (required) |
| features | `recheck`, `adjudicate`, `approve_unique`, `consolidate_duplicates`, `practice` |
| `max_items` | 1 to 32 (default 8) per stage per tick |
| `interval_s` | 60 to 3600 (default 300) |
| `expires_at` | now + at most 90 days (default 90) |

Credentials are variables named `PAL_COG_<PROFILE>_READ` / `_WRITE` and are provisioned by the operator
in `~/.config/palimpsest/palimpsest-cognition-maintenance.env` (0600). They must be dedicated maintenance
credentials (the existing profile capture credential is not reused). The generator and the health command
never read them.

A policy never lapses silently. `health` warns `renewal_due` from 14 days out and alerts `policy_expired`
afterwards; an expired or absent policy runs nothing. Renew with `generate --overwrite` (the same command
with a new window); there is no auto-renewal, because renewal is the owner's decision.

## Status, health and the stale alert

`status` and `health` read local files only (no credential, no network, no state database) and print
booleans, counts and fixed codes. `health` also sets the exit code: 0 healthy, 1 warning
(`renewal_due`), 2 alert. Alerts: `stale` (no successful tick within three of the policy's intervals),
`never_succeeded` (no record three intervals after the file was written), `policy_*`, `config_invalid`.
A tick is *successful* when it completes `ok` or is held by design (protected scope or pending
pre-cutover): the service is alive and obeying its limits. Outages, credential problems and errors count
as failures and raise `consecutive_failures`.

This follows the `palimpsest-memory-guard` pattern: a read-only, hardened oneshot
(`palimpsest-cognition-maintenance-health.service`) on its own timer (10 minutes) that exits non-zero on
a finding, so it appears under `systemctl --user --failed` exactly as a guard failure does, and its JSON
carries `ok` like the guard's.

## Units

`palimpsest-cognition-maintenance.service` is a oneshot run by `.timer` (3 minutes after login, then 5
minutes after the previous run ends; `OnUnitInactiveSec` follows `--interval-s`). It matches
`palimpsest-candidate-check.service` (`UMask=0077`, `NoNewPrivileges=true`, bounded `TimeoutStartSec`,
`python -I`) and adds `PrivateTmp`, `ProtectSystem=strict` with `ReadWritePaths` limited to the
maintenance root, `RestrictAddressFamilies`, `StartLimitBurst=10` per 30 minutes (a runaway guard that
still allows a 5-minute timer) and an `EnvironmentFile` for the credential variables. The health unit
has no `EnvironmentFile` and a read-only root. A oneshot plus timer was chosen over a long-running
unit so a hung pass is killed by the timeout and each pass is a fresh process; the engine's durable
cursor, ledger and intents make that equivalent to a resident loop.

`install-dry-run --target DIR` renders the units and an `INSTALL-PLAN.txt` into `DIR/systemd/user/`
only. It never runs `systemctl`, imports no process-spawning module, and refuses `~/.config/systemd`,
`$XDG_CONFIG_HOME/systemd` and system directories. The checked-in units are generated by the same
renderer and a test keeps them identical.

```bash
python -I -m palimpsest.domains.cognition.maintenance_operator generate --root ~/palimpsest-nine/cognition-maintenance \
    --authorized-by OWNER --personal-owner CAPTURE_PRINCIPAL
python -I -m palimpsest.domains.cognition.maintenance_operator install-dry-run --target /tmp/cognition-units
python -I -m palimpsest.domains.cognition.maintenance_operator health --root ~/palimpsest-nine/cognition-maintenance
```

## Coexistence with `palimpsest-candidate-check` (15 minutes)

The existing check classifies each pending candidate against profile-local recall and caches
`cognition-local/candidate-check.json`. It never approves, rejects or promotes and keeps no claim on a
candidate, so there is nothing to double-adjudicate: the only writer of a decision is this service.
The two share no state (different files, different locks) and no ordering is declared between them.
A candidate that the maintenance service decides mid-run is skipped by the check, which only classifies
`pending` rows.

Plan: (1) leave the check running unchanged while maintenance is rehearsed and for its first review
window; it is an independent, differently-implemented read of the same queue. (2) Compare its
`exact_match` verdicts with the service's consolidations; any disagreement is a bug report, not a
reason to promote. (3) Retire it only by the owner's decision once the health command has been quiet for
a window of the owner's choosing. Do not point both at the same decision file, and do not give the
check a write credential.

## Not covered

* Rehearsed only on synthetic in-process authorities; no live profile, credential, authority or systemd
  directory was read or changed. `systemd-analyze verify` was run on the rendered units, which proves
  syntax, not that `ProtectSystem=strict` runs under the user manager on this host.
* The pre-cutover directory layout is not known to this package: a request is detected by an entry
  whose name begins with the profile name (`sol.json`, `sol-request/`; not `solstice`). Confirm against
  `~/palimpsest-nine/precutover-pending` before relying on it.
* The protected check is the authority's own `protected_review` health flag at pass time; a scope whose
  grants appear later is caught on the next pass.
* The service's Python needs this module installed; the existing venv must be upgraded to this build.
* `personal_owner` must equal the principal that captured the candidates; the right value was not read
  from any live authority.
* No evidence of model-visible benefit or production latency.
