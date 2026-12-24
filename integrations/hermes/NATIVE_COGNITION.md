# Native private-chat cognition evidence

`palimpsest_cognition_evidence` gives a model in a **private, signed-in Hermes Webapp chat** bounded,
read-only, exact-revision evidence: at most 8 records and 4 KiB, as `{id, revision, content}` plus
`read_only` and `untrusted_data` markers. It never binds a working set, captures, saves, hands out a
reusable handle or writes. The model supplies one query (`{"query": "..."}`, at most 512 characters);
actor, surface, profile and scope never come from tool arguments, the provider constructor or the environment.

## Host contract (not in upstream Hermes)

Upstream Hermes at `064c0c9df2d1df27a813b5978bcd11fd757dcb2d` has no per-turn identity for memory providers,
so this repository ships it as a patch: `integrations/hermes/data/hermes-private-turn-admission-064c0c9d.patch`
(`agent/private_turn_admission.py`, `tui_gateway/private_turn_admission.py`, three call sites). Apply it to a
**clean separate checkout** of exactly that revision, never to a running installation:

```sh
python -c "from pathlib import Path; from integrations.hermes.admission import prepare_admission_host as p; print(p(Path('HERMES_CHECKOUT'), check=True))"
```

Drop `check=True` to apply; a second run reports `already_prepared`. Any other revision, a dirty tree or an
unexpected patch file is refused. The host mints a `PrivateTurnAdmission` per turn in
`prompt_turn._run_prompt_submit`, passes it to provider tool calls as the `turn_admission` keyword, and ends it
when the turn ends (a tool that captured it earlier can no longer use it). Its `current()` re-asks the host
whether the same login, browser-credential generation, live socket and session are still in force.

Admitted: a turn whose attached sockets are all live gateway WebSockets that the Webapp browser credential admitted
(`web_session_sockets.admission_of`, current per `webapp_sign_in.is_current`), carrying one server-minted
non-native login, with no turn author, room, bot, group, synthetic or subagent provenance. Everything else is
an `UnsupportedTurn` and the tool answers `unavailable / surface_unsupported`.

### Where this is and is not supported

* **Supported:** the in-process path (`hermes_cli.web_routers.chat_ws._gateway_ws_in_process`), where the
  tracked browser socket and its verified `auth_identity` reach the turn.
* **Refused with the base patch alone:** the default relayed path (`web_server_session_relay.relay` → gateway).
  The gateway sees only a native ticket (`provider: local`, `relayed_login: true`); it receives neither the
  login's provider/issuer/user nor its browser-credential generation, and cannot ask the web process whether
  the sign-in is still valid. The base patch classifies it `relayed_login_unverifiable` and the tool answers
  `unavailable / surface_unsupported`. Nothing is inferred from the `relayed_login` mark.
* **Supported with the additive relay patch:** `hermes-private-relay-064c0c9d.patch`, applied after the base
  (`prepare_admission_host(path, relay=True)` applies both, in order, to a clean pinned checkout). The dashboard
  carries the login it verified for a browser-credential-bound sign-in across the relay under a short lease
  that sign-out revokes at once and that lapses within about 10 s if the dashboard stops. A standalone
  dashboard login with no browser-credential binding, a non-owner login, group, room, other-profile and older
  gateway turns stay unsupported. See `PRIVATE_RELAY.md`. Isolated acceptance is not a live qualification.
* **Not applicable:** an older rollout Hermes tree differs from the pinned revision,
  the patch does not apply to it, and it lacks `webapp_sign_in.is_current`; there admission classifies as
  unsupported. No installed host was changed.

## Operator grant

Provision `cognition-chat.json` (mode 0600, owner only) in the profile home with exactly these string
fields: `provider`, `issuer`, `user_id` (the login as the Webapp stamped it), `home` (canonical profile home),
`endpoint`, `namespace`, `workspace` (the configured authority scope) and `generation` (change on every
regrant). `authority.json` must name a private read credential directly inside the home. Removing the file or
changing `generation`/scope/credential revokes access, including for a call already in progress: the grant, the
host admission and the evidence are rechecked before anything is returned. The dashboard's
`cognition-owner.json` is a different grant and does not enable chat.

## Defaults and opt-out

Offered by default when the plugin is active, the host exposes the contract and `PALIMPSEST_COGNITION` is not
`0`/`off`; each call still needs the grant. `PALIMPSEST_COGNITION=0` removes the tool and answers `disabled`.
`palimpsest_cognition_status` reports, per turn and without reading memory, `available`, `disabled`,
`needs_configuration` (`host_admission_unavailable`, `owner_grant_required`, `engine_unavailable`) or
`unavailable` (`surface_unsupported`, `profile_mismatch`, `selection_unavailable`). At most 8 evidence calls
per turn.

## Verification

`python -m unittest tests.test_hermes_private_turn_admission` always checks the patch, preparer and contract.
With `PALIMPSEST_HERMES_ADMISSION_SOURCE=<Hermes checkout at the pinned revision>` (cloned, never modified) and,
if needed, `PALIMPSEST_ADMISSION_SITE=<host site-packages>`, it applies the patch and runs
`tests/hermes_admission_acceptance.py` in a subprocess: a real `_run_prompt_submit` turn, real `WSTransport`,
browser-credential tracking and rotation, tool dispatch, `MemoryManager`, this provider, the cognition bridge
and a real MCP authority app (synthetic in-memory OpenSearch fixture, synthetic browser socket and model).
