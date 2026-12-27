# Unattended cognition maintenance operator

The operator layer runs the remote maintenance engine in isolated profile scopes. The engine and authority retain ownership of review policy, holds, durable intents and remote commits. This operator does not enroll profiles, change authority policy, or provide a fallback when its required scope configuration is absent or invalid.

Code: `palimpsest/domains/cognition/maintenance_operator.py` (alias `palimpsest.cognition_maintenance_operator`). Tests: `python -m unittest tests.test_cognition_maintenance_operator -v`.

## Scope configuration and profile selection

`generate` and `tick` require a private, owner-only regular JSON file at `~/.config/palimpsest/maintenance-scopes.json`. Use `--scopes PATH` to select another file. Its top-level value is a map from profile names to scope objects containing exactly the operator's connection identity: `endpoint`, `namespace`, and `workspace`. Endpoints must be loopback MCP URLs of the form `http://127.0.0.1:PORT/mcp`. Configure distinct scope identities and distinct credential environment-variable names for each profile. Do not put credential values in this file.

Example for one profile (replace the values with your own, and set the file mode to `0600`):

```json
{
  "writer": {
    "endpoint": "http://127.0.0.1:18001/mcp",
    "namespace": "demo/writer",
    "workspace": "writing"
  }
}
```

`generate` selects all listed profiles unless you repeat `--profile NAME` to select a subset.
`tick` uses the generated manifest, optionally narrowed by `--profile`, and checks each entry
against the independent scope file. Adding a name to the map alone does not enroll it.
Names must match `[a-z0-9][a-z0-9_-]{0,31}`. Credential names use uppercase and convert
hyphens to underscores; conflicting names such as `team-a` and `team_a` are rejected.

## What a pass does

For each profile, in isolation (own deployment file, lock, state directory, credentials, health record):

1. Refuse if the file is invalid, names a scope outside the private allowlist (`scope_not_authorized`), or its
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

## Optional systemd examples

See `examples/systemd/user/`. No authority service names or ordering are assumed.

`palimpsest-cognition-maintenance.service` is a oneshot run by `.timer` (3 minutes after login, then 5
minutes after the previous run ends; `OnUnitInactiveSec` follows `--interval-s`). It uses `UMask=0077`, `NoNewPrivileges=true`, bounded `TimeoutStartSec`,
`python -I` and adds `PrivateTmp`, `ProtectSystem=strict` with `ReadWritePaths` limited to the
maintenance root, `RestrictAddressFamilies`, `StartLimitBurst=10` per 30 minutes (a runaway guard that
still allows a 5-minute timer) and an `EnvironmentFile` for the credential variables. The health unit
has no `EnvironmentFile` and a read-only root. A oneshot plus timer was chosen over a long-running
unit so a hung pass is killed by the timeout and each pass is a fresh process; the engine's durable
cursor, ledger and intents make that equivalent to a resident loop.

`install-dry-run --target DIR` renders the units and an `INSTALL-PLAN.txt` into `DIR/systemd/user/`
only. It never runs `systemctl`, imports no process-spawning module, and refuses `~/.config/systemd`,
`$XDG_CONFIG_HOME/systemd` and system directories. The checked-in units are generated by the same
renderer and a test keeps them identical.

The CLI requires an explicit `--root` for `generate`, `tick`, `status` and `health`.
These paths match the example units. Adjust `--python`, `--root` and `--scopes` on
`install-dry-run` to render different paths. Review before enabling any timer.

```bash
root="$HOME/.local/state/palimpsest/maintenance"
python="$HOME/.local/share/palimpsest/venv/bin/python"
module=palimpsest.domains.cognition.maintenance_operator
"$python" -I -m "$module" generate --root "$root" --profile writer \
    --authorized-by OWNER --personal-owner CAPTURE_PRINCIPAL
"$python" -I -m "$module" install-dry-run --target "$(mktemp -d)"
"$python" -I -m "$module" status --root "$root"
```

## Safe migration

1. Inventory existing maintenance roots, scope files, per-profile policies, unit/timer files, environment variable names and credential ownership. Keep a private backup before editing anything.
2. Create the owner-only regular scope file with only profiles intentionally maintained. Verify the endpoint, namespace and workspace for each profile against its owning authority, and ensure scopes and environment-variable names are distinct. Do not copy credentials into the file.
3. Validate the new file and compare its profile set with the intended set. Preserve existing policy files, state, health records, holds, and pending intents; do not regenerate policies merely to change the deployment path.
4. Render units to a disposable target with `install-dry-run`; inspect paths and scope-file selection. Do not install or enable units until the operator confirms the intended profiles and credentials are provisioned.
5. Run local status/health checks, then a deliberately selected profile tick and inspect sanitized outcomes. Keep existing backup and rollback material until the new setup is verified. A rollback restores the previous configuration and units; it must not discard or replay unresolved intents.

If you have pending pre-cutover work, preserve your `--precutover-dir PATH` argument
on every tick, including in custom units. The examples do not assume a hold directory.
Check that an entry such as `writer.request.json` holds the corresponding profile before
allowing writes. Never discard or automatically replay these requests.
