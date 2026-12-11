# Hermes managed credentials

The repository includes a scope-bound Hermes provider adapter, not a general
endpoint switcher or a bundled Hermes installation. Generic clients can use
[MCP](agents.md#mcp-clients) without loading the provider. Discover the target
server's tools before relying on any integration: native OpenSearch authority
does not implement the adapter's SQLite capture, document or session flows.

## Native OpenSearch setup

The native provider lets Hermes use the selected Palimpsest authority for
both retrieval and its built-in memory store. The installer probes the host and
supports both host contracts:

- **native store hook** — the runtime implements
  `MemoryProvider.create_memory_store`; setup selects
  `memory.provider_store: true` and routes the built-in store through the
  authority.
- **plugin provider** — the runtime discovers memory providers from
  `$HERMES_HOME/plugins/<name>/` through `plugins.memory` (Hermes v1.0.0 and
  later). Setup installs the same plugin package, sets `memory.provider:
  palimpsest`, and leaves `memory.provider_store` unset because that host does
  not define it.

A runtime exposing neither capability is refused by name; stock Hermes is never
silently patched.

### Catalog install

The provider is also published as a catalog plugin (`palimpsest`, category
`memory`), which needs no installer step. A catalog install reads the authority
settings from Hermes' secret scope when the profile has no
`.palimpsest/authority.json`:

| Variable | Meaning |
| --- | --- |
| `PALIMPSEST_AUTHORITY_ENDPOINT` | `http://<loopback>:<port>/mcp` — loopback HTTP only |
| `PALIMPSEST_AUTHORITY_NAMESPACE` | Authority namespace, e.g. `hermes-vm/default` |
| `PALIMPSEST_AUTHORITY_WORKSPACE` | Authority workspace, e.g. `vm-local` |
| `PALIMPSEST_READ_TOKEN` | Scoped read credential |
| `PALIMPSEST_WRITE_TOKEN` | Scoped write credential (optional) |

A profile that carries `authority.json` always uses it, so the installer path
and a catalog install can coexist; a partial or malformed environment
configuration fails closed and names the variable, never its value. Every name is
resolved through Hermes' profile secret scope only: the process environment belongs
to the profile that launched Hermes, so a runtime that does not expose
`agent.secret_scope.get_secret` leaves the environment configuration unconfigured
instead of borrowing the launching profile's endpoint and tokens. The
committed plugin directory is generated (`scripts/build_hermes_plugin.py`) and a
test fails the build if it drifts from source.

### Pinned compatibility patch

The adapter supports one upstream revision,
`a428f5344f777ccafe389c79d5b09384abef1437`. Prepare a **separate clean
checkout** at that commit; the checkout identity is the exact commit plus the
exact patched worktree:

```sh
palimpsest prepare-hermes --source "$HERMES_SOURCE" --check
palimpsest prepare-hermes --source "$HERMES_SOURCE"
```

Both commands refuse a different commit, a nested directory, a dirty tree, and
an otherwise prepared tree that also carries unrelated tracked edits or
untracked files. An exactly prepared worktree is idempotent. Keep the patch
applied but uncommitted: committing it moves `HEAD` off the pin, after which the
preparer no longer recognizes the checkout. Run a Hermes launcher that actually
uses that prepared checkout; the installer checks the runtime rather than
trusting the checkout's presence.

### Managed provider lifecycle

With the OpenSearch authority running, an existing Hermes profile, and dedicated
owner-only token files, run:

```sh
palimpsest install hermes \
  --host-command "$HERMES_COMMAND" --hermes-home "$HERMES_HOME" \
  --endpoint http://127.0.0.1:15301/mcp --namespace agent/default --workspace profile \
  --read-token-file "$PALIMPSEST_READ_TOKEN_FILE" \
  --write-token-file "$PALIMPSEST_WRITE_TOKEN_FILE"
```

Setup verifies both authenticated roles before touching the profile, then
installs `plugins/palimpsest` with an ownership receipt
(`.palimpsest-ownership.json`: installer schema, owner, adapter, version and a
SHA-256 for every installed file). On a native-store host it selects the native
store; on a plugin-provider host it selects the provider plugin and verifies
the provider's hooks and tool schemas after activation. Either way it enables
unattended maintenance for ordinary supported operations. It does not change
other approval settings, migrate local notes, replay old review proposals, or
restart Hermes. Use a fresh Hermes session after the supported host reload.

A re-run is safe and is the supported upgrade path:

- the exact current payload is idempotent (a missing or stale receipt is
  rewritten);
- a directory with a valid receipt whose every file still matches the recorded
  hash is upgraded as a commit-or-rollback swap: the new payload is staged
  beside it, the old directory is renamed aside, the new one is swapped in and
  read back, and only then is the profile config activated;
- if activation fails, the previous plugin and config are restored; a backup
  left by an interrupted swap is finished or restored on the next run;
- any directory without a valid receipt, any modified or extra file, the legacy
  managed adapter, and the `palimpsest-native.enabled` native marker are refused
  and never overwritten. An install created before ownership receipts existed
  has no receipt, so it is treated as unowned unless its files exactly match the
  current payload (re-running then records a receipt); otherwise remove it
  manually and reinstall.

`palimpsest update` updates the engine wheel, not the copy of a provider already
installed in a Hermes profile. Re-running `palimpsest install hermes` performs
the managed upgrade.

### Limits and constraints

- **No uninstall or downgrade command.** Upgrades roll back only within one
  attempt. To remove the integration, stop Hermes, set `memory.provider:
  builtin` (or remove `memory.provider` / `memory.provider_store`), and delete
  `plugins/palimpsest` only after confirming its ownership receipt matches every
  file. Do not remove `palimpsest-native.enabled` with the plugin; the installer
  treats it as the legacy-native marker and will not replace it.
- **One text change per call.** The authority applies one revision-compare-and-
  swap per request: a multi-operation batch or a pre-resolved `matched_entry` is
  refused with a reissue-as-one-operation instruction rather than queued.
  Entries are text bounded by the host's configured memory character limits;
  there is no binary or attachment path.
- **Explicit approval wins.** If `memory.write_approval` is on, every foreground
  or background write is staged, including a revision-guarded provider store;
  `allows_unattended_maintenance` never bypasses it. Setup refuses to run when
  the host already reports `memory.write_approval` enabled rather than override
  it.
- **Process-local hook.** The hook hands the host a live Python object, so it
  needs `plugins.isolation: in_process`. Under `plugins.isolation: host` the
  provider store cannot be used; with `memory.provider_store: true` the host
  fails closed instead of writing `MEMORY.md`/`USER.md`. Do not enable the store
  under host isolation.

## Legacy managed adapter

The explicit `palimpsest install hermes --legacy-hermes` command copies the
legacy adapter and a manifest into the selected Hermes home. It does not
validate that the loader activates it, provision credentials or change the
active conversation. Do not confuse it with the reversible local stdio client
installer.

1. Use the compatible Hermes loader and deployment-supported configuration.
   The adapter advertises `bearer_token` and otherwise resolves
   `PALIMPSEST_TOKEN` through the approved profile's secret handling. Keep the
   token in managed configuration, never chat, a URL or a committed client file.
2. Verify the loaded provider and active profile. An explicit provisioned
   credential takes precedence. A valid bound secret scope is authoritative:
   a miss does not borrow ambient credentials or another profile's secret
   source. An unstamped launch mapping is accepted only when both profile
   identities match the adapter's supported default. Older runtimes without
   the scope API retain environment compatibility.
3. For a missing credential, check the active profile's configured secret
   source instead of increasing the timeout or copying a token between profiles.
   Evaluation uses a separate read-only configuration and cannot inherit the
   production credential.

For Hermes loader and secret-source setup use the [Hermes Agent documentation](https://hermes-agent.nousresearch.com/docs).

## Verification limits

Check transport and authenticated health first. Then reload through the
supported Hermes mechanism and try a known eligible query and an unrelated
query in a fresh conversation. Finally verify delivery in the intended model
request if prompt context matters. A fresh subprocess does not refresh a
cached conversation, and passing health does not establish recall or latency.
The optional request hooks described in [Agent clients](agents.md) are source
composition and test evidence, not automatic activation by adapter install.

## RPC response integrity

The provider validates the correlated JSON-RPC response and bounds JSON/SSE
reads. A malformed, oversized or mismatched response is not a successful
operation or necessarily a credential problem. If a mutation fails after being
sent, inspect the exact target or supported replay state before deciding what
to do; the provider does not automatically retry the write. See [Security](security.md)
and the [API overview](api.md).
