# Setup and secure the authority

## Optional in-process JSON adapter

Install `palimpsest-memory[opensearch-json]` from a wheel, or install
`.[opensearch-json]` from the source checkout. Import
`adapters.opensearch_json.create_app` explicitly and supply a native credential
registry and an `OpenSearchService` for the same namespace and workspace.
The base install does not load the adapter, and the factory opens no listener.

`POST /v1/dispatch` accepts only:

- `health` with `"args": {}`. It verifies the configured authority and returns
  fixed-shape scope and backend metadata, not documents or raw cluster data.
  JSON reports the effective `credential_role` (`read` for every accepted
  credential) and the verified mapping `schema` (`palimpsest-authority-v1`, or
  the `v2`, `v3-historical-lexical` or `v4-conflict` generation selected by its
  own opt-in). MCP `memory_health`
  instead reports the authenticated credential's `read` or `write` role and
  reports `palimpsest-authority-v1` as a fixed value. The payload fields match,
  but these values need not.
  Verification failures, including malformed backend metadata, return a
  sanitized 503 `authority_unavailable` with no fallback.
- `select_retained_revision` (or `memory_select_retained_revision`) with string
  `id` and positive integer `revision`. This operation stays off unless the
  service is configured with `enable_exact_revision_metadata=True`.
- `browse` (or `memory_browse`) with integer `limit` (1–25, default 20) and
  `offset` (0–1000, default 0), when the factory is configured with
  `enable_browse=True`. It returns current eligible record bodies and public
  metadata, not vectors or history. The authority rechecks each candidate
  against the current record. Follow `next_offset` even if a page is empty;
  this is not a snapshot.

For typed in-process access, use `async with OpenSearchJsonClient(service,
registry, token) as client` from `adapters.opensearch_json_client`, then await
`client.select_retained_revision(id, revision=1)`. It uses the same ASGI
route and authenticates on every call. There is no URL to configure, listener,
or fallback. It returns only verified metadata for the requested revision,
including the content digest but not the body. SQLite has no equivalent exact
revision operation: its `inspect` follows linked fact IDs and returns bodies
in the history. The client does not translate between the two contracts.
To use the separate browse opt-in, construct
`OpenSearchJsonClient(service, registry, token, enable_browse=True)` and await
`client.browse(limit=20, offset=0)` within its async context.

All operations require exactly one valid bearer Authorization header of at most 4096
characters, not a general header limit.
Authentication is fresh on every dispatch. `/v1/dispatch/` is not redirected.

`max_requests` separately caps live HTTP requests and outstanding worker calls
per app (503 when the applicable cap is full). HTTP slots cover body receipt
through response; worker slots cover thread-pool wait, authentication and
execution. If the host cancels an HTTP request, its worker keeps its slot until
completion. The adapter does not cancel admitted worker calls. `max_body_bytes`
bounds cumulative POST body bytes. `body_timeout` is a deadline for body
receipt only. Body checks precede routing and authentication, so 408 or 413 can
precede 401.
## Prerequisites

- OpenSearch reachable from the MCP server host, with the k-NN plugin enabled.
  The deployed version must support the adapter's REST contract: `knn_vector`
  with cosine similarity and the setting `index.knn.derived_source.enabled`,
  which the adapter requires to be explicitly disabled for full vector readback.
  Validate initialization, mapping verification, and a read/write smoke test
  against the actual version before using an index for durable records.
- A **new, concrete, dedicated index** for exactly one namespace/workspace
  pair. Do not reuse an alias, a wildcard, the old vector projection, or an
  index shared with another application.
- An OpenSearch identity scoped to that index: create permission for one-time
  initialization, and permission to read cluster identity, index metadata and
  scoped documents and to write documents at runtime.
- An OpenAI-compatible embedding service. Configure the base URL to which the
  provider appends `/embeddings` (include the API prefix if needed). The service
  receives `{"model": ..., "input": [...]}` and must return compatible vectors.
- A Python installation with the `mcp` extra, and the `palimpsest-mcp-http`
  entry point (or `python -m adapters.palimpsest_mcp_http`).
- TLS for any non-loopback OpenSearch or embedding endpoint. HTTP is accepted
  only for explicit loopback origins in development.
## Configuration

Supply configuration through a private environment or secret manager. Do not
put these values in a command line, a URL, a repository file or chat. Unknown
`PALIMPSEST_OPENSEARCH_AUTHORITY_*` settings are rejected at startup rather
than ignored.

| Setting | Required | Purpose |
| --- | --- | --- |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_URL` | Yes | OpenSearch origin, e.g. `https://opensearch.example.internal:9200`; no path |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_ALLOW_REMOTE` | For non-loopback | Explicit boolean (`1`, `true` or `yes`) allowing a remote origin |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_INDEX` | Yes | Exact dedicated index name, e.g. `palimpsest-authority-example-v1` |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_DIMENSION` | Yes | Vector size pinned to the embedding model, e.g. `768`; integer 1–4096 |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_AUTH_MODE` | Yes in practice | `bearer`, `api_key`, `basic` or `none`; omitted mode selects bearer when a key is supplied and none otherwise. Explicit bearer and API-key modes require a key. |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_WRITER_LABEL` | No | Non-secret audit label for the write credential (default `authority-writer`). Audit records identify the credential, not a person using it. |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_API_KEY` | For `api_key`/`bearer` | Already-encoded key; bearer mode sends `Bearer`, api_key mode sends `ApiKey` |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_USERNAME`, `..._PASSWORD` | For `basic` | Basic credentials; username cannot contain `:` |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_CA_FILE` | For private TLS | PEM trust root for the OpenSearch endpoint |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_TIMEOUT` | No | Per-request timeout as a number |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN` | To serve | MCP read credential, 32–8192 printable non-space ASCII characters |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_WRITE_TOKEN` | To serve | Distinct credential for both reads and mutations, with the same bounds |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_MAINTENANCE_READ_TOKEN` | Optional, static-token mode only | Dedicated, restricted personal read credential; configured only together with its write pair |
| `PALIMPSEST_OPENSEARCH_AUTHORITY_MAINTENANCE_WRITE_TOKEN` | Optional, static-token mode only | Dedicated, restricted personal candidate-review credential; no capture or administration |
| `REMOTE_GPU_EMBEDDING_URL` | Yes | OpenAI-compatible embedding endpoint |
| `REMOTE_GPU_EMBEDDING_MODEL` | Yes | Exact pinned model ID; stored in the mapping and each active document |
| `REMOTE_GPU_EMBEDDING_ALLOW_REMOTE` | For non-loopback | Explicit boolean allowing a remote embedding endpoint |
| `REMOTE_GPU_API_KEY` | If required | Bearer credential for the embedding service, separate from OpenSearch and MCP credentials |

Static maintenance credentials must be distinct from each other and from the
normal read/write pair. The normal pair remains unchanged when the optional pair
is absent. Maintenance credentials are ignored by registry-backed mode and do
not grant access there. Do not configure them with protected review. The read
credential is limited to health, browse, inspect, and retained-revision metadata;
the write credential is limited to health and candidate list/inspect/approve/reject.

Notes that matter in practice:

- The URL must be an origin. A path such as `https://host:9200/opensearch`
  refuses.
- A non-loopback OpenSearch origin requires HTTPS **and** credentials. An
  unauthenticated remote endpoint refuses at startup.
- A non-loopback embedding endpoint requires HTTPS.
- `auth_mode=none` is only coherent for a loopback OpenSearch origin, and
  supplying a key alongside `none` refuses.
- The model ID and dimension are not free to change after initialization. They
  are part of the mapping identity; a different value requires a new index (and
  new embeddings). Do not try to repoint the process at an index built for
  another model.
- Both MCP tokens are required at startup even if you only intend to read. The
  server binds them to the process; it does not provision or rotate them.
## Security model

Keep credentials separate by role:

| Credential | Used for | Recommended scope |
| --- | --- | --- |
| OpenSearch initialization identity | Creating and verifying the index once | Index create/manage for that one index; not used by the daily process |
| OpenSearch runtime identity | Identity checks, search and document writes | Read cluster identity and index metadata; read/write documents on that one index; no index create/delete or administrative writes |
| MCP read token | Read-only MCP tool calls | One role, one workspace |
| MCP write token | Mutating MCP tool calls | One role, one workspace |
| Embedding API key (if required) | Computing query and document vectors | The embedding service only |

The MCP listener is loopback-only. It binds `127.0.0.1` or `::1`, rejects other
bind hosts, and the application additionally rejects any request whose client
address is not loopback. Do not put it behind a reverse proxy to make it
"remote"; use an approved relay on the host, or run the MCP server where the
client is. The OpenSearch endpoint may be remote, but the MCP endpoint may not.

Every MCP request must carry exactly one `Authorization` header with the
`Bearer` scheme.
The server hashes the presented token, compares it in constant time against the
configured read/write hashes, and rejects a workspace mismatch. Scope is
server-controlled: `x-palimpsest-` headers for agent, deployment, workspace,
namespace or principal are refused with 403. Tool
arguments are checked against the advertised schema, and unknown arguments or
unsupported operations are refused rather than delegated to SQLite.

Token hashes are held in memory for the life of the process. Rotation or revocation
requires a restart; there is no credential administration tool in this mode.
Because the MCP endpoint is loopback-only, local filesystem/process access is
still a trust boundary. TLS protects remote OpenSearch and embedding traffic;
it does not encrypt the memory at rest. Use OpenSearch's own access control,
TLS, disk encryption and snapshot protection for data at rest.

Operational cautions:

- Keep secrets in the service's secret environment, not in shell history.
- Do not reuse an MCP token across workspaces; the token is bound to one.
- Do not let the runtime identity create or delete indexes. A compromised
  runtime token should be able to read/write documents, not rebuild the corpus.
- The embedding endpoint sees memory text and queries in transit. Treat it as a
  data processor, not just a utility.
