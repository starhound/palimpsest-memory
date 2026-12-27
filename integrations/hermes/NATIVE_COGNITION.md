# Native private-chat cognition evidence

`palimpsest_cognition_evidence` gives a model in a **private, signed-in Hermes Webapp chat** bounded,
read-only, exact-revision evidence: at most 8 records and 4 KiB, as `{id, revision, content}` plus
`read_only` and `untrusted_data` markers. It never binds a working set, captures, saves, hands out a
reusable handle or writes. The model supplies one query (`{"query": "..."}`, at most 512 characters);
actor, surface, profile and scope never come from tool arguments, the provider constructor or the environment.

## Host contract (not in upstream Hermes)

Upstream Hermes has no per-turn identity for memory providers, so this repository ships it as a patch pair
per supported revision (`integrations.hermes.admission.REVISIONS`):

| Hermes revision | base patch | relay patch |
| --- | --- | --- |
| `064c0c9df2d1df27a813b5978bcd11fd757dcb2d` | `hermes-private-turn-admission-064c0c9d.patch` | `hermes-private-relay-064c0c9d.patch` |
| `4f19896848cf7d09d934ec99c12f1c2e6c7de6ec` (v1.1.1 + carried commits) | `hermes-private-turn-admission-4f198968.patch` | `hermes-private-relay-4f198968.patch` |

Each base patch adds `agent/private_turn_admission.py`, `tui_gateway/private_turn_admission.py`, and three TUI tool-dispatch call sites. The `4f198968` base patch additionally wires queued local-session admission through `gateway/local_turn_admission.py`, `session_controls.py`, `session_authority.py`, `session_ingress.py` and `run_turn_runner.py`. Apply it to a **clean separate checkout** of exactly a supported revision, never to a running installation:

```sh
python -c "from pathlib import Path; from integrations.hermes.admission import prepare_admission_host as p; print(p(Path('HERMES_CHECKOUT'), check=True, relay=True))"
```

Drop `check=True` to apply; a second run reports `already_prepared`. Use `relay=False` for the base patch alone. The preparer picks the patch sequence from the
checkout's own revision. **What a revision is:** a `HEAD` commit equal to the pinned commit, or a `HEAD` whose tree
is byte-identical to that commit's tree (a re-committed `git archive`; the trees are pinned in `REVISIONS`). So the
patches apply to the *tracked tree* of `4f19896` only. A live installation at that commit that carries untracked
local files (the room, delegation and memory-store overlay) or edited tracked files is **not** the pin: the
preparer refuses it ("local changes"), leaves it untouched, and the supported route is a separate clean
`git archive 4f19896 | tar -x` copy. None of the patched paths is one of those overlay files, but the patch is
only qualified against the pinned tree, not against any particular overlay. Any other revision, a dirty tree or
an unexpected patch file is refused, naming the supported revisions.

The host mints a `PrivateTurnAdmission` per turn in `prompt_turn._run_prompt_submit`, passes it to provider tool
calls as the `turn_admission` keyword, and ends it when the turn ends (a tool that captured it earlier can no
longer use it). Its `current()` re-asks the host whether the same login, browser-credential generation, live
socket and session are still in force.

### Which turn a tool call belongs to (4f198968) and the stale-tool-thread gap

Hermes dispatches tool calls on worker threads (`ToolExecutor.submit_all`, `_dispatch_worker`, the terminal approval
batch) and resolves the memory-provider call *inside* the worker. At `064c0c9d` the admission is stamped on the
agent for the turn's duration and read when the call is resolved, so a worker that outlives its turn (an abandoned
or interrupted batch) and resolves during a **later** turn on the same agent reads the later turn's stamp. That is
a known residual risk of the `064c0c9d` patch and is not changed there.

The `4f198968` patch closes it by deciding the turn at dispatch: `bind()` puts `(agent, admission)` in a
`ContextVar` on the turn's own thread (nothing is stored on the agent); Hermes starts every tool worker with
`propagate_context_to_thread`, a copy of the dispatching context taken at submit. A worker therefore holds the
admission of the turn that dispatched it, `release()` ends that admission with its turn, and a late worker sees an
ended admission (`UnsupportedTurn("turn_ended")`, answered `unavailable / surface_unsupported`) even while a later
turn is bound. A thread started without that context, a subagent (a different agent object) and any other
turn see nothing. The retry after an interrupt is a new turn with a new admission. No grant is added, the provider
and `memory_manager.caller_scope` checks are unchanged, and identity still comes only from the host. Limit: a
tool worker that Hermes starts *without* copying the context loses the admission and is refused (fail closed); it
never gains one.

Admitted: a turn whose attached sockets are all live gateway WebSockets that the Webapp browser credential admitted
(`web_session_sockets.admission_of`, current per `webapp_sign_in.is_current`), carrying one server-minted
non-native login, with no turn author, room, bot, group, synthetic or subagent provenance. Everything else is
an `UnsupportedTurn` and the tool answers `unavailable / surface_unsupported`.

### Queued local DMs (4f198968)

For the local gateway FIFO, a successful browser-authenticated DM submission keeps its actual `WSTransport` beside the exact `(profile, session, principal, request_id, admission_id)` only in process memory. Registration happens only when the authority creates a fresh row, never on a retry. The transport is not added to the durable row or receipt and can be consumed only once, by the matching claimed row. When that row reaches the real `run_conversation` boundary, the host admits it only if it is a visible viewer input on a current `Platform.LOCAL` session with no author/shared-display provenance. The same verified browser credential/socket checks and turn-scoped `ContextVar` binding are then used; release ends the admission for late workers too. A restarted queue has no ephemeral transport and therefore refuses cognition for recovered rows. A retry cannot replace the transport already correlated to that request. Model fields, profile/actor arguments and durable row contents cannot create or select an admission.

This is not blanket local-session permission: native TUI/internal sockets, automation, hidden/system rows, group/shared sessions, non-owner or revoked logins, changed sessions and uncorrelated/recovered queue work remain denied. The base patch also preserves the existing direct in-process browser path. The additive relay patch retains only dashboard-verified, owner login leases; it does not infer identity from the native ticket or `relayed_login` flag.

### Where this is and is not supported

* **Supported:** the in-process path (`hermes_cli.web_routers.chat_ws._gateway_ws_in_process`) for both supported pins; qualifying queued local viewer turns are added on `4f198968`. Both require a tracked browser socket and verified `auth_identity` at the actual turn. The exact queued transport is ephemeral and bound to one FIFO row.
* **Refused with the base patch alone:** the default relayed path (`web_server_session_relay.relay` → gateway). The gateway sees only a native ticket (`provider: local`, `relayed_login: true`); it receives neither the login's provider/issuer/user nor its browser-credential generation, and cannot ask the web process whether the sign-in is still valid. A missing relay verifier is a normal fail-closed condition; ordinary chat remains available.
* **Supported with the additive relay patch:** `hermes-private-relay-<revision>.patch`, applied after the base (`prepare_admission_host(path, relay=True)` applies both, in order), for an authenticated dashboard/Desktop-relayed owner login with a live short lease. Sign-out revokes at once and a lost renewer expires the lease. On `4f198968` the installer adds a third patch for the default tab and separately pinned standalone Basic dashboard login. A standalone login without a current browser credential or this explicit opt-in, non-owner logins, groups, other profiles and older gateway turns remain unsupported. See `PRIVATE_RELAY.md`. Isolated acceptance is not live qualification.
* **Not applicable:** an older rollout Hermes tree differs from the pinned revision, the patch does not apply to it, and it lacks `webapp_sign_in.is_current`; admission remains unsupported. No installed host was changed.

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

`python -m unittest tests.test_hermes_private_turn_admission` always checks the revision table, patches, preparer
and contract modules for every supported revision.
With `PALIMPSEST_HERMES_ADMISSION_SOURCE=<Hermes checkout containing the pinned commits>` (read only through
`git archive`, never cloned into or modified) and, if needed, `PALIMPSEST_ADMISSION_SITE=<host site-packages>`,
it applies each revision's patches to a private re-committed copy and runs `tests/hermes_admission_acceptance.py`
in a subprocess: a real `_run_prompt_submit` turn, real `WSTransport`, browser-credential tracking and
rotation, tool dispatch, `MemoryManager`, this provider, the cognition bridge and a real MCP authority app
(synthetic in-memory OpenSearch fixture, synthetic browser socket and model). On `4f198968` it also runs
`LateToolThreads`: workers started with `propagate_context_to_thread` on a real thread pool that resolve the call
themselves, covering a late call during a later turn (both dispatch paths), a late call with no turn running,
concurrent batches across turns, the per-turn call limit under concurrency, an interrupted turn and its retry,
a subagent object, a group session and a context-less thread. `PALIMPSEST_ADMISSION_REVISIONS=4f1989,064c0c`
limits the real-host run to revisions by commit prefix. `tests.test_hermes_private_relay` does the same for the
relay patches (`PALIMPSEST_HERMES_RELAY_SOURCE`, `PALIMPSEST_HERMES_RELAY_PYTHON` with pytest, pytest-asyncio,
ruamel.yaml and python-multipart).

### Contract check of Hermes `4f198968` against `064c0c9d`

Diffed with `git archive` copies of both trees: `tui_gateway/prompt_turn.py` (turn-start payload and a background
notice wire id; the `run_body` / `_invoke_agent` structure is unchanged), `agent/inline_tool_executors.py` (video
replay only), `hermes_cli/webapp_sign_in.py` (`gave_native_app` now returns `(login, in_body)`; `is_current` is
unchanged) differ. `agent/tool_executor.py`, `agent/memory_manager.py` (`handle_tool_call(..., **kwargs)` with
`caller_scope`), `hermes_cli/web_server_session_relay.py`, `hermes_cli/web_session_sockets.py`,
`tui_gateway/ws.py`, `tui_gateway/hosted_room_driver.py`, `gateway/session_identity.py`, `gateway/run_api.py`,
`gateway/run_bootstrap.py` and `gateway/runtime_bootstrap.py` are byte-identical. The relay patch is therefore the
same change on both revisions (only `index` lines differ).
