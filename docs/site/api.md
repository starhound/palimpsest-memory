# API and contracts

**OpenSearch MCP (0.19.0):** When `memory_health` advertises `browse_sources: true`, `memory_browse` accepts optional `sources` for exact source filtering. Filtered responses include `scope_count` and `matched_count` alongside `results` and `next_offset`. Older servers require unfiltered pagination. Reject inconsistent pages instead of interpreting them as an empty store.

## Transport and support map

| Surface | Authority / entry point | Read and write support |
| --- | --- | --- |
| CLI and Python | SQLite; `palimpsest-cli`, `palimpsest.store.Store`, `palimpsest.service.Service` | CLI has its own command subset (`--help`); Service registry and local Python methods are separate contracts. Trusted filesystem, not remote IAM. |
| JSON HTTP | SQLite; `palimpsest-global`, `adapters/global_http.py` | Canonical dispatch with registry permissions, plus dedicated routes below. No OpenSearch authority mode. |
| MCP stdio | SQLite; `palimpsest-mcp`, `adapters/palimpsest_mcp.py` | Registered tools, mostly `memory_*`, under local filesystem authority; engine settings tools are not a stdio admin path. |
| MCP Streamable HTTP | SQLite; `palimpsest-mcp-http --storage-backend sqlite`, `adapters/palimpsest_mcp_http.py` | Registered tools over `/mcp`, not the entire registry; bearer on each request, live registry authorization on each underlying dispatch. |
| MCP Streamable HTTP, authority mode | OpenSearch; `palimpsest-mcp-http --storage-backend opensearch`, `adapters/opensearch_authority_mcp.py` | Loopback-only `/mcp`; fixed scope; separate read and write bearers; exact tool list below. |
| Agent/provider | Supported MCP clients or the Hermes adapter in `adapters/hermes.py` | Installer manages local stdio configuration. The shipped Hermes adapter has guarded default endpoint/profile bindings and a separate opt-in read-only evaluation path, not an arbitrary endpoint selector. Its schemas do not establish that all advertised tools exist on the backend. |
| Browser | `adapters/local_ui.py` → SQLite JSON HTTP; `adapters/authority_viewer.py` → OpenSearch MCP | Workspace UI can expose scoped search, inventory, inspection and explicitly enabled management; authority bridge offers bounded read-only inventory, search and detail. Browser routes are not general-purpose dispatch endpoints. |

## Authenticated HTTP

The SQLite JSON HTTP listener serves authenticated `GET /v1/health` (a direct JSON object) and `POST /v1/dispatch` (a `result` member on success, an `error` object on refusal). A `result` can be a list, object or other operation-specific value. Scope combines the configured Store with the authenticated principal; never send `namespace`, `workspace`, or `principal` to select another tenant. See [security](security.md#namespace-workspace-and-visibility) for allowed read coverage and visibility.

```json
{
  "operation": "search",
  "args": {"query": "integration tests", "limit": 5}
}
```

```bash
# PALIMPSEST_TOKEN must already be supplied by your secret manager.
curl --fail --silent --show-error   -H "Authorization: Bearer $PALIMPSEST_TOKEN"   -H 'Content-Type: application/json'   --data '{"operation":"search","args":{"query":"integration tests","limit":5}}'   http://127.0.0.1:15400/v1/dispatch
```

Avoid verbose HTTP logging and shell tracing around credentials. For shared process hosts, prefer a client library or protected header file over secrets exposed in command arguments.

### HTTP route map

| Route | Purpose and limits |
| --- | --- |
| `GET /v1/health` | Authenticated Store/Service health; not a readiness guarantee for optional providers. |
| `POST /v1/dispatch` | Canonical operations, permissions and replay rules in the [catalog](reference/operations.md). Supports opt-in `X-Palimpsest-Response-Metadata: effective-search-scope-v1` for `search_hybrid`, and `X-Palimpsest-Activity: lifecycle-v1` for bounded response observations. These headers do not grant scope. |
| `POST /v1/graph-activity`, `POST /v1/collection-activity` | Scoped, bounded subscriptions; [graph activity](graph-activity.md) defines receipts, gaps and observation limits. Not a general event log. Unavailable when writes are fenced. |
| `POST /v1/source-oauth-configure`, `POST /v1/source-authorization-complete`, `POST /v1/source-oauth-callback` | Dedicated authenticated admin-only secret intake; use documented [source connection flows](source-connections.md), not generic dispatch or MCP for OAuth secret material. |

See `adapters/global_http.py`, `adapters/source_auth_transport.py`, `palimpsest/graph_activity.py`, and `palimpsest/collection_stream.py` for routing and body/identity checks. [Operations](operations.md) documents admission and unknown outcomes.

## MCP discovery and OpenSearch authority

Use `initialize → tools/list → tools/call` on the intended transport. MCP protocol errors, tool errors (`isError`) and HTTP admission/authentication failures are different envelopes. Tool annotations are hints, not grants. Deployed discovery and the server's live guards take precedence over a static schema or client method name. For SQLite, `adapters/palimpsest_mcp.py` and `adapters/mcp_generated.py` define the registered tools and their Service calls, including compound tools; `contracts/operations.py` defines canonical operations and aliases.

| OpenSearch authority tools | Contract |
| --- | --- |
| `memory_health`, `memory_usage` | Verify the configured mapping/scope; read process-local usage windows. Neither is a data export or a backup. |
| `memory_search_hybrid`, `memory_browse`, `memory_inspect` | Read scoped records. Search accepts bounded point-in-time or interval recall and a `limit` of 1–20; prefetch caps it at eight. Browse uses bounded offsets, not a stable cursor; inspect returns the current revision and retained history of an active record. |
| `memory_bsc_project_source`, `memory_bsc_association_recall`, `memory_bsc_sequence_recall` | Writers can optionally materialize a structured source revision. Readers can recall eligible current associations and steps without a stored projection. |
| `memory_remember` | Write bearer only. Commits content with a vector, optionally using `request_id` for matching initial creation. Do not assume a creation replay works after the record changes. |
| `memory_correct`, `memory_forget` | Write bearer only. Require `id` and `expected_revision`; correct also requires replacement content and source. `memory_forget` accepts optional `request_id` for an atomically committed content-free operation receipt: identical replay confirms the one tombstone. `memory_forget_receipt` (`id`, `expected_revision`, `request_id`, write bearer) is the read-only reconciliation path: it validates the authenticated actor, scope, target, inspected/result revisions and request ID, never tombstones on a missing or invalid receipt, and appends no mutation audit event. Conflicts or missing responses require inspection or this receipt read, not a blind retry or new ID. Request IDs are reserved authority-wide per scope by an atomic claim document, so concurrent or sequential reuse on another target fails closed. Older authorities that do not advertise the read-only receipt capability remain unconfirmed with no fallback. |

This list is complete for the authority adapter at this revision. It has no SQLite document/session/task, candidate approval, source-connection, BSC maintenance, scoped ACL, registry admin, retention or audit-chain operations. The BSC/entity *ranking signals* are not the SQLite BSC projection and recall APIs. See [authority lifecycle and limits](opensearch-memory-authority.md#tool-and-lifecycle-reference), `adapters/opensearch_authority_mcp.py`, and `palimpsest/opensearch_authority.py`.

## Administrative settings

The [generated authorization inventory](admin-settings-authorization.md) is the exact writable-key list. In SQLite JSON HTTP, call `engine_settings_read`, then submit `engine_settings_update` with the returned `expected_version` and a nonempty `changes` object. SQLite MCP HTTP exposes `memory_engine_settings_read` and `memory_engine_settings_update` with the same authorization and CAS rules. A stale JSON HTTP version returns 409; MCP reports a tool refusal. Re-read the same listener's state before proposing a new change. Versions and live overrides are process-local; separate listeners can differ and restart restores operator configuration. The audit records change evidence, not persisted settings. OpenSearch authority and its viewer do not support these settings; stdio has no shortcut around principal checks.

The SQLite viewer's `/api/settings` and `/api/settings-update` require a browser session; updates additionally require separately provisioned and elevated management. Neither route edits environment, backend, model, endpoint or credentials. Source: `palimpsest/admin_settings.py`, `adapters/palimpsest_mcp.py`, `adapters/palimpsest_mcp_http.py`, `adapters/local_ui.py`.

## Python

```python
from palimpsest.store import Store
from palimpsest.service import Service

store = Store('/absolute/local/demo.sqlite3')
service = Service(store)
print(service.dispatch('health', {}))
```

This trusted-local example does not authenticate a remote principal. Remote adapters must authenticate and pass server-derived identity rather than trusting fields in a request. `palimpsest.client` provides `LocalClient` and the filesystem-backed `OfflineClient`, plus `RemoteClient` for SQLite JSON HTTP (not MCP). `RemoteClient` sends matching identity assertions and exposes a subset of dispatch; its [typed read-overload signal](read-overload.md) covers only specific methods.

## Discover before calling

[Operation reference](reference/operations.md) lists the current Service registry's required and optional arguments, permissions, and replay support. It is generated from `contracts.operations.REGISTRY`; transport-specific wrappers may expose a subset or use prefixed tool names. Use MCP `initialize → tools/list → tools/call` to discover the actual deployed tool schema. Unknown arguments are errors, not hints.

Typical refusal classes include invalid arguments, authentication/authorization refusal, request-ID conflict, schema incompatibility, and work-budget exhaustion. Do not retry a mutation blindly after an unknown transport outcome.

Use the [reference index](reference/index.md) to find capability families and maintainer-only entry points; the registry is not a list of all module CLIs, browser routes, local tools or OpenSearch operations.
