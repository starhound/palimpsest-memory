# Private cognition behind the dashboard's gateway relay

`hermes-private-relay-064c0c9d.patch` and `hermes-private-relay-4f198968.patch` are the **second, additive**
Hermes host patches, one per supported revision (the two are the same change; only `index` lines differ). Apply
the one for your revision to Hermes `064c0c9df2d1df27a813b5978bcd11fd757dcb2d` or
`4f19896848cf7d09d934ec99c12f1c2e6c7de6ec` **after** that revision's `hermes-private-turn-admission-<rev>.patch`
(it amends `tui_gateway/private_turn_admission.py`, which the base creates; it does not apply alone).
`prepare_admission_host(path, relay=True)` selects and orders the patch sequence from the checkout's revision and refuses
every other revision, a checkout with untracked files or tracked edits, and a relay patch without its base. The
relay patch does not touch the per-turn binding (`4f198968`'s `ContextVar`); it adds no grant.
The base patch admits a turn on a direct Webapp socket and answers
`UnsupportedTurn("relayed_login_unverifiable")` for a chat a standalone dashboard relays
(`hermes_cli.web_server_session_relay`) because the gateway there sees only a native ticket. This patch
replaces that refusal with a verified path and leaves every other refusal in place.

## Standalone Basic owner login on 4f198968

With `relay=True`, the installer applies `hermes-private-dashboard-4f198968.patch`
after the relay patch on this revision only. It binds a default browser tab to
the serving authority only for a current tracked browser sign-in and no explicit
profile or instance. A standalone single-owner dashboard may separately opt in:

1. Configure authenticated Basic login and issue the [private chat grant](NATIVE_COGNITION.md)
   for that verified owner in the served profile. Do not use a preview grant.
2. Pin the SHA-256 digest of the exact private `cognition-chat.json` bytes in
   `HERMES_PRIVATE_DASHBOARD_GRANT` in the dashboard process environment. Do not
   compute the pin from an incoming request or auto-refresh it at startup.
3. Restart the prepared dashboard and gateway and sign in on a fresh connection.
   Confirm that sign-out revokes access. Deleting or replacing the grant ends
   the authorization; regranting requires an independently updated pin.

The server binds proof to a gateway ticket, rechecks the provider session on
renewal and never forwards the dashboard access token. Without this opt-in,
standalone Basic sign-in alone does not qualify. Native bootstrap tickets,
shared conversations and automated submissions remain ineligible.

## How the login crosses the relay

1. The dashboard admitted the client's socket on a sign-in bound to the browser credential
   (`web_session_sockets.admission_of`, `webapp_sign_in.is_current`). On `4f198968`, an opted-in dashboard ticket may instead carry the revocable proof described above. The relay never accepts
   a native login, the embedded TUI child or an unverified socket as proof.
2. `relayed-login-mint` (a private verb on the gateway's control socket, reachable by the same OS user
   only, strict envelope) records the provider, issuer and user the dashboard verified, for the profile and
   runtime instance it dials, and mints the ordinary dashboard-login ticket bound to it. A login that is not
   the machine owner (`gateway.owner_identity`) gets no lease; the chat is relayed as before and stays
   unsupported for cognition.
3. The answer returns the ticket and a **lease secret** to the dashboard only. The ticket's grant carries
   a one-way digest of the lease (`relay_login_ref`) into the redeeming socket's identity; the secret
   cannot be derived from it, and nothing is sent to the browser, a model argument, a log or a file.
4. While this process still finds the login current it renews the lease every 3 s
   (`relayed-login-renew`). The gateway's lease lapses 10 s after the last renewal, so a stopped or crashed
   dashboard, or an unreachable control socket, is a revocation. Sign-out (`browser_credential.rotate`)
   revokes at once (`relayed-login-revoke`) and closes the client socket with 4401; the socket ending for any
   reason revokes too, on both sides. A reconnect is a new ticket, a new lease and a new reference.
5. At each turn the gateway's `admit_turn` takes the provider, issuer and user from the lease record, never
   from the socket's identity keys, the relayed flag or any client frame. It requires every mark the gateway
   put on a relayed native socket, a lease still in force whose subject, profile and runtime instance equal
   the socket's, the serving session's profile to be the one the lease was minted for, one open socket, and
   no group, room, bot, author, subagent or synthetic provenance (the base's checks, unchanged). The
   admission's `current()` re-reads the lease, the socket and the session at every delivery.

## What it does not do

* It does not make a standalone dashboard login without a browser-credential binding private: that login is
  never carried, because nothing could revoke it on sign-out.
* The revocation bound if the dashboard cannot send a revoke is the 10 s lease. Sign-out in a live dashboard
  is immediate.
* The control channel's trust boundary is the same OS user, as for the existing relayed `subject` and `via`:
  a process running as that user can already mint tickets and read the profile.
* It does not change the direct (WSTransport) path beyond also refusing the server's own `server-internal` provider.
* Use a clean pinned checkout for both processes and keep the previous runtime for rollback.

## Acceptance

`tests/hermes_relay_acceptance.py` runs inside the prepared Hermes tree (real relay, lease keeper, control
verbs, `TicketStore`, `GatewayRuntimeAPI` redemption, `WSTransport`, `admit_turn`, credential rotation; the
network hops, browser socket, identity provider and agent are synthetic):

```
PALIMPSEST_HERMES_RELAY_SOURCE=<hermes checkout containing the pinned commits> \
PALIMPSEST_HERMES_RELAY_PYTHON=<python with Hermes' dependencies, pytest, pytest-asyncio, ruamel.yaml, python-multipart> \
python -m unittest tests.test_hermes_private_relay -v
```

It archives Hermes at each pinned commit into a temporary directory, applies that revision's patch sequence in
order, and runs 19 cases per revision: positive admission and late revocation (sign-out and lease lapse), disconnect/reconnect, egress,
native/bootstrap-only, non-owner, group and room, other profile, forged references, an older gateway, and the
verbs' envelope rules.
