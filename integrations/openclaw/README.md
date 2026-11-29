# Palimpsest memory slot for OpenClaw

An OpenClaw memory-slot plugin backed by the Palimpsest authoritative memory
service (OpenSearch authority mode, MCP Streamable HTTP, stateless JSON
responses). It provides:

- **Authenticated authority health** — engine identity, server scope,
  embedding dimension and both credential roles are verified before the slot
  reports ready.
- **Fused automatic recall** — lexical + vector + BSC + entity recall from
  `memory_search_hybrid`, injected as a bounded, framed block for trusted owner
  turns.
- **Memory tools** — recall, inspect, immediate durable write, and
  revision-guarded correction/forget.
- **No raw conversation capture** — only explicit, user-directed writes.

Runtime dependencies: none. Peer: `openclaw` (tested against `2026.11.11`).
Runs inside the Gateway process, which OpenClaw requires to be Node.js 24.16.0+
on the 24.x line or 26.1.0+ (24.22.1+/26.12.1+ recommended for security; Node
22, 23 and 25 are unsupported). The plugin's `engines.node` declares the same
range.

## Install

`integrations/openclaw` is the plugin package root in a source checkout and is
also bundled into the Palimpsest Python wheel at the same path. The wheel ships
`README.md`, `index.js`, `lib/*.js`, `openclaw.plugin.json` and `package.json`;
`tests/` is source-only and is never packaged. `palimpsest install openclaw`
installs the bundled copy.

From this directory (the plugin package root):

```bash
openclaw plugins install -l /absolute/path/to/integrations/openclaw \
  --force --accept-capabilities
```

`-l` links the working tree instead of copying it. For a copied install drop
`-l`. `--force` acknowledges a local (non-ClawHub) source; `--accept-capabilities`
accepts the plugin's declared memory capability. The command also selects the
memory slot (`plugins.slots.memory`) and records the install for the next
Gateway start. Do not publish this package (`"private": true`).

## Configuration

Non-secret settings live in `openclaw.json` under
`plugins.entries.palimpsest-memory.config`:

```json
{
  "plugins": {
    "entries": {
      "palimpsest-memory": {
        "enabled": true,
        "hooks": { "allowConversationAccess": true },
        "config": {
          "endpoint": "http://127.0.0.1:15301/mcp",
          "namespace": "openclaw",
          "workspace": "global",
          "autoRecall": true,
          "recallLimit": 6,
          "recallBudgetBytes": 4096,
          "timeoutMs": 3000,
          "allowConversationAudience": false,
          "allowConversationWrites": false
        }
      }
    },
    "slots": { "memory": "palimpsest-memory" }
  }
}
```

The endpoint must be the literal loopback MCP URL served by
`palimpsest-mcp-http` in authority mode: `http://127.0.0.1:<port>/mcp` or
`http://[::1]:<port>/mcp`. Credentials in the URL, query strings, fragments,
non-loopback hosts, HTTPS and redirects are refused before a socket is opened.

`hooks.allowConversationAccess: true` is the host's gate for
`before_prompt_build` on non-bundled plugins, so automatic recall needs it.
The manifest also declares `contracts.conversationAccess: ["read"]`, which asks
for the same grant during capability review; the explicit config value always
wins and is required for linked or load-path installs. Without it the host
blocks the hook with an `openclaw plugins doctor` diagnostic while health and
tools keep working.

`namespace` and `workspace` are **expectations**, not routing inputs: the
server derives scope and the plugin verifies the health response matches. A
namespace can contain slash-separated segments (for example `agent/default`);
a workspace is a single segment. Neither value is normalized. A client-supplied
scope header would be rejected by the authority server.

Credentials come only from the Gateway environment:

```bash
export PALIMPSEST_READ_TOKEN='...'   # read role
export PALIMPSEST_WRITE_TOKEN='...'  # write role
```

Both are optional independently for a manually installed plugin, but must be
distinct when both are set. Any setting whose name looks like a credential is
refused rather than ignored. Tokens are never logged, returned in tool output,
or included in health messages.

Activation paths differ deliberately. `palimpsest install openclaw` (CLI
activation) requires both `PALIMPSEST_READ_TOKEN` and `PALIMPSEST_WRITE_TOKEN`
in the environment and verifies that each authenticates with exactly the
`read` and `write` role before it touches the host; it refuses to activate
when either is missing or holds the wrong role. A plugin installed manually
(for example with the `openclaw plugins install` command above) and started
without them keeps an explicit degraded mode instead of silently falling
back: with a read credential but no write token the slot reports read-only
`degraded`, and without a readable read credential it reports `unavailable`.

## Health contract

`Health: ready` requires all of:

| Check | Requirement |
| --- | --- |
| transport | authenticated `memory_health` over loopback |
| identity | `status=ok`, `engine=Palimpsest`, `memory_backend=opensearch`, `authoritative=true` |
| scope | `namespace` and `workspace` equal the configured expectations |
| embedding | positive integer `embedding_dimension` |
| read role | `credential_role === "read"` for `PALIMPSEST_READ_TOKEN` |
| write role | `credential_role === "write"` for `PALIMPSEST_WRITE_TOKEN` |

A server build that omits `credential_role` is refused with an upgrade message;
it is never treated as ready. Without a write token the slot reports
`degraded` (read-only). Missing or rejected read credentials report
`unavailable`.

```bash
openclaw memory status
# Provider: palimpsest-memory (selected memory slot)
# Health: ready
```

## Tools

| Tool | Access | Behaviour |
| --- | --- | --- |
| `palimpsest_health` | read | Authenticated health; no memory content |
| `palimpsest_recall` | read | Fused search; untrusted excerpts with id + revision |
| `palimpsest_inspect` | read | Current revision, optional revision guard and line window |
| `palimpsest_remember` | write | Immediate durable write, no review queue |
| `palimpsest_correct` | write | Compare-and-swap on `expected_revision` |
| `palimpsest_forget` | write | Compare-and-swap tombstone; requires `confirm: true` |

Writes require trusted owner authority (`owner-private` audience) and the write
credential. On revision conflict the tool returns `status: "conflict"` with the
current revision when readable; it never retries the refused mutation. On an
unconfirmed write outcome the tool reports `write_outcome_unknown` so the
record is inspected before any retry.

## Automatic recall

A `before_prompt_build` hook (registered with `requiresToolAuthority`) searches
the fused authority with the turn prompt and prepends a block framed as
untrusted stored data. It runs only when:

- `autoRecall` is true and the prompt is non-empty;
- the turn carries an `owner-private` memory audience (or a conversation
  audience when `allowConversationAudience` is true);
- the same record revision has not already been injected into that session.

The block is bounded by `recallBudgetBytes`, one line per record, with control
characters, delimiters and HTML metacharacters escaped. Failures are silent
apart from a fixed warning code; recall never blocks a reply.

## Capabilities and limits

Declared `providerRuntime` capabilities: `sources: ["memory"]`,
`pagination: false`, `candidates: []`, `projectFilter: false`. The plugin does
not claim session-transcript search, transcript pagination, automatic candidate
enumeration, project filtering or a `store` capability; writes are exposed as
plugin tools instead of the neutral store interface.

- One authority server serves one namespace/workspace; provision one endpoint
  per scope.
- `openclaw memory search` reads Memory Core's sidecar index only and refuses
  when another plugin owns the slot. Use the agent tools or Active Memory for
  Palimpsest recall.
- Recall content is untrusted data. Framing and escaping are policy reminders,
  not a guarantee that a model ignores injected instructions. Read tools are
  marked `resultContentSource: "network"`.
- Recall excerpts are bounded; this plugin does not stream or paginate.
- No production connections are made by the test suite; all tests use a
  localhost mock authority.

## Tests

The suite is source-checkout-only: `tests/` is excluded from the npm `files`
list and from the bundled wheel, so an installed plugin ships without test
fixtures.

```bash
npm test    # node --test
```

The suite covers configuration and endpoint refusal, MCP transport (auth,
redirect, timeout, malformed/oversized responses, FastMCP 1.30 single-text
fallback), health role/scope verification, fused search, revision-guarded
correction/forget, registration of the slot/tools/hook, framing and recall
deduplication. Total: 59 tests, no external dependencies.

`openclaw plugins validate` is a tool-plugin authoring check and reports that
this entry "does not expose tool or feature authoring metadata"; use
`openclaw plugins lint`, `openclaw plugins inspect palimpsest-memory` and
`openclaw memory status` for this plugin.

## License

MIT, the same license as the Palimpsest engine; `package.json` declares
`"license": "MIT"`.