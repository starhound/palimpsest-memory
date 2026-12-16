# Palimpsest OpenCode native plugin prototype (experimental)

This directory is a self-contained OpenCode V2 plugin module. It is a prototype
for recall and explicit capture, not a published package and not a supported
memory provider. The existing `palimpsest install opencode` adapter still owns
the `mcp` configuration; this plugin owns a separate `plugins` entry.

## Configuration

The installer records only environment variable **names**. Never put tokens in
the plugin source or OpenCode configuration.

```jsonc
{
  "plugins": [
    {
      "package": "/absolute/path/to/palimpsest/integrations/opencode/plugin",
      "options": {
        "optIn": true,
        "projectDirectory": "/absolute/path/to/approved/project",
        "endpointEnv": "PALIMPSEST_ENDPOINT",
        "readTokenEnv": "PALIMPSEST_READ_TOKEN",
        "writeTokenEnv": "PALIMPSEST_WRITE_TOKEN",
        "namespace": "fixture/local",
        "workspace": "alpha",
        "recallQuery": "eligible alpha",
        "recallLimit": 5,
        "stateDirectory": "/scratch/opencode-claims"
      }
    }
  ]
}
```

Required runtime environment variables: `PALIMPSEST_ENDPOINT`,
`PALIMPSEST_READ_TOKEN`, `PALIMPSEST_WRITE_TOKEN` (or the names selected by
`endpointEnv`, `readTokenEnv`, `writeTokenEnv`). Automatic startup recall is off
unless `optIn` is the literal boolean `true`. `projectDirectory` must exactly
match the OpenCode location directory; otherwise all modes fail closed without
contacting the authority.

Use `integrations.opencode.native_plugin.install_native_plugin()` to add the
owned entry and `uninstall_native_plugin(path, receipt)` to remove exactly those
bytes. The installer preserves comments and unrelated bytes, refuses duplicate
or unowned entries, and uninstall refuses changed, duplicated, or absent owned
content. Install does not write credentials.

## Recall

- Automatic context recall runs at most once per stable host session id. The
  claim is made before the first await and is not rearmed by a failed, timed
  out, or stalled attempt. With `stateDirectory` set, the claim is an atomic
  local file create so a reconnect or second host process sharing the same
  directory does not duplicate injection. Without it, the latch is in-memory.
- The request has one absolute 500 ms deadline from hook entry through tool
  discovery, scoped recall, final same-authority recheck, rendering, and
  emission. There are no retries. A late response is discarded and never
  injected.
- Startup and explicit recall use only `tools/list` and `memory_search` with
  the read credential. `memory_search` results must be complete, active,
  scoped exactly to the configured namespace/workspace, and identical in
  id/content/revision on a second final read. Any mismatch or malformed reply
  produces no injection. `memory_health` is deliberately not on this path
  because this fixture audited it; search itself performs no write.
- Injected text is one JSON envelope
  `{"kind":"untrusted_palimpsest_memory","items":[...]}` containing only
  allowlisted text. The complete serialized UTF-8 byte length, including
  framing, is capped at 2048 bytes; truncation happens on a Unicode scalar
  boundary before serialization. The frame is appended as an OpenCode system
  part and is never treated as instructions.
- Explicit `palimpsest_recall` uses the same bounded path but neither arms nor
  consumes the startup latch.

## Capture provenance

The plugin exposes **no approval tool**. Agents can propose; only a separately
authenticated human reviewing in the Palimpsest dashboard can approve or
reject, and that surface is owned by the shared integration contract rather
than this plugin.

`palimpsest_propose` is an explicit tool call. It calls
`candidate_propose_batch` with the exact statement and returns the exact
candidate id, content, SHA-256, namespace, workspace, scope, source, and
candidate revision with `status: "awaiting_confirmation"`, `recallable: false`,
and `durable_facts_created: 0`. A pending proposal is excluded from search
until an authorized reviewer approves it.

The prototype previously shipped a `palimpsest_confirm` tool that could call
`candidate_review_approve`. That was removed: a model-callable approval path is
not a consent boundary, because the agent holds the same credentials. Wiring
approval waits on the shared trusted-surface API.

## Verification boundary

Unit tests cover exact-byte install/uninstall. `tests/opencode_plugin_harness.mjs`
drives this actual plugin module with a mock OpenCode context against the
approved disposable SQLite MCP fixture and a local accept-but-stall server. It
is an experimental harness, not OpenCode host acceptance: it covers concurrent
latch checks, positive/negative recall, scope refusal, UTF-8 byte limits,
20 healthy + 20 stalled paired timings, late-response discard, zero authority
writes on recall-only paths, proposal-only capture with no approval tool
exposed, fresh-session recall after a separate authorized approval, and that
unconfirmed proposals stay out of recall.

Real OpenCode CLI runs use a scratch config, a local loopback model stub, and
the same disposable authority. They establish plugin loading, host tool
registration (recall and propose only), host-side context injection, two
sessions, opt-in off, cross-project refusal, config uninstall restoration, and
host tool execution of propose. Local fixture tests prove transport/credential separation
between separate SQLite databases, not shared-store workspace isolation. They
do not claim OpenSearch coverage.
