# OpenSearch as the authoritative memory backend

`palimpsest-mcp-http --storage-backend opensearch` is the **experimental**
alternative to the default SQLite authority. Choose one authority, not two.
This process opens no SQLite database, runs no SQLite source-refresh scheduler,
and has no local fallback. One versioned OpenSearch document holds each active
record's text, metadata, entity keys and embedding together. Clients speak
Streamable HTTP MCP at `/mcp`; the server speaks OpenSearch REST directly, not
a generic vector gateway. See the pinned [CLI branch](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/adapters/palimpsest_mcp_http.py#L313-L403),
[MCP tool registry](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/adapters/opensearch_authority_mcp.py#L134-L191)
and [storage implementation](https://github.com/starhound/palimpsest-memory/blob/main/palimpsest/opensearch_authority.py#L188-L427).

This is not the same feature as pointing SQLite at a derived OpenSearch vector
projection. In SQLite mode, `PALIMPSEST_NATIVE_VECTOR_BACKEND=opensearch` selects
only a derived index; SQLite remains authoritative. In authority mode
`--storage-backend opensearch` makes OpenSearch authoritative, rejects an
explicit `--db`, and rejects a separate vector selector.

!!! warning "Evaluate before you depend on it"
    This is a bounded core, not SQLite feature parity. Current-evidence
    attribution, operator-managed Git document sync, and the candidate queue
    have narrow opt-in paths. Generic source sync and
    automatic capture from the pinned Hermes CLI, gateway, and TUI are not
    supported as equivalent workflows. Do not
    cut over a live Hermes profile or remove an existing SQLite store until the
    missing integration and migration paths are proven. See
    [Limitations and migration](#limitations-and-migration).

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

## At a glance: SQLite mode versus OpenSearch authority

| Concern | SQLite mode (default) | OpenSearch authority mode |
| --- | --- | --- |
| Authoritative store | One local SQLite database selected with `--db` | One concrete OpenSearch index named by `PALIMPSEST_OPENSEARCH_AUTHORITY_INDEX` |
| Storage dependency | Local filesystem | Reachable OpenSearch cluster with k-NN, plus an embedding endpoint |
| Local database opened | Yes | No; the SQLite code path and refresh scheduler are not started |
| Vector indexing | Optional derived projection selected separately | The `vector` field in the same authoritative document |
| Main interfaces | Local CLI/Python, JSON HTTP, MCP, viewer | MCP HTTP (`/mcp`), optional bounded in-process JSON, and a separate read-only MCP viewer bridge |
| Capture/review candidates | Yes | Opt-in writer-only candidate queue and separate review. Approved items enter ordinary authority recall. |
| Source evidence and retrieval attribution | Current evidence and attribution; opt-in temporal references for exact attested links | Opt-in current-revision and policy-gated temporal evidence references; separate owned current or point-in-time retrieval receipts |
| Correction history | Full correction lineage | Durable metadata for new corrections while the record remains eligible; no reconstructed events for older snapshots. |
| Source connectors and document sync | Yes | Opt-in operator-managed Git sync and grant-checked reads; no general connector parity. |
| Retention preview/execute, audit checkpoints | Yes | Scoped expiry and confirmation-bound tombstones; opt-in signed audit checkpoints |
| Automatic Hermes memory capture | Yes, against the local SQLite service | Provider callback tested in isolation only. The pinned CLI's real turn path does not enqueue; gateway and TUI capture remain disabled. |
| Backup tooling | [Identity-bound SQLite backup and restore drill](recovery.md), including required evidence key sidecars | No application-level backup; use OpenSearch snapshots |
| Supervised drain (`--drain-on-exit`) | Supported | Opt in on POSIX |
| Status | Default, full feature set | Experimental, bounded core |

Choose **SQLite mode** when one host is the trust boundary, when you need
capture/review, provenance, retention or the dashboard, or when you want the
simplest recoverable deployment. Choose **OpenSearch authority** only when you
specifically need the authoritative memory in an existing, replicated
OpenSearch cluster and you accept the reduced surface above. If you are unsure,
stay on SQLite.

## What the authority mode actually stores

The default index mapping is `palimpsest-authority-v1`. To enable native
`operational` writes, set `PALIMPSEST_OPENSEARCH_AUTHORITY_OPERATIONAL=true`,
choose a new dedicated concrete index, and run `--initialize-authority` to
create `palimpsest-authority-v2`. Keep the same opt-in on every handle to that
index. A generation mismatch fails verification; initialization does not
convert a v1 index or repair an incomplete v2 mapping. Each document has:

| Field | Type | Meaning |
| --- | --- | --- |
| `namespace`, `workspace` | keyword | Scope, fixed in the mapping metadata and checked on every operation |
| `state` | keyword | `active` or `forgotten` |
| `revision` | integer | Starts at 1; increments on correction or forget |
| `updated_at` | date | Server-generated UTC timestamp |
| `content` | text | At most 4096 characters |
| `source` | keyword | At most 256 characters; a label, not a full evidence record |
| `category` | keyword | One of `general`, `user_pref`, `fact`, `procedure`, `preference`, `operational`. The native authority accepts explicit `operational` writes and can return them in ordinary recall; prefetch excludes them. |
| `entity_keys` | keyword | Case-folded entity keys extracted from content (at most 16) |
| `model` | keyword | Pinned embedding model ID |
| `creation_digest` | keyword | Stable digest used to validate idempotent replay |
| `vector` | knn_vector | Cosine HNSW vector with the configured dimension |
| `conflict_status`, `conflict_group`, `conflict_members` | keyword | Only in the v4-conflict generation: reviewed decision state, its group and both claim IDs |
| `conflict_events` | object (stored only) | Only in the v4-conflict generation: appended decision records (`event_id`, `winner_id`, `rationale`, `citations`, evidence snapshot, actor, request ID) |

The index is created with `knn: true`, `knn.derived_source.enabled: false`, no
aliases, no required routing, and `dynamic: strict`. The mapping `_meta` records
the schema, embedding model, namespace and workspace. Startup and storage
operations compare the live mapping against those expectations; a mismatch
refuses instead of adapting or migrating the index.

Startup pins the cluster and index UUIDs. Storage operations check identity
again and refuse a detected replacement. The checks are observations, not a
REST precondition on index UUID: do not replace indexes or allow unrelated
writers while the service is running. `memory_usage` is process-local and does
not contact OpenSearch.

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

## Initialize the index explicitly

Initialization is a separate operator step. Run it with the index-create
identity, then switch the service to the least-privilege runtime identity. The
command creates the index if it is absent, or verifies it if it already exists,
prints `OpenSearch authority index verified`, and exits 0. It never rewrites an
incompatible index. Initialization checks embedding configuration but does not
call the embedding service or require MCP tokens. It does not start a listener.

```bash
palimpsest-mcp-http --storage-backend opensearch --initialize-authority \
  --namespace memory-example --workspace project-alpha
```

Use the same `--namespace` and `--workspace` that the serving process will use.
Both are written into the mapping metadata and checked later; they are not
interchangeable labels. A second run is a verification, not a migration.

Initialization fails with a fixed error if:

- the index exists but its mapping, model, schema, namespace, workspace,
  dynamic mode, k-NN settings, aliases or routing differ;
- the cluster is not OpenSearch or identity values are unusable;
- the endpoint cannot be authenticated or reached;
- creation is not acknowledged.

If the outcome is ambiguous (for example a timeout during creation), inspect the
index and its mapping before retrying. Do not delete an index to make an error
go away unless you have independently established that it contains no data you
need.

## Start the server

Run the serving process with the runtime identity and both MCP tokens already
supplied:

```bash
palimpsest-mcp-http --storage-backend opensearch \
  --namespace memory-example --workspace project-alpha --port 15301
```

The MCP endpoint for this example is `http://127.0.0.1:15301/mcp`. This process
does not serve JSON HTTP `/v1/dispatch`, MCP stdio or the dashboard. The tree
contains a [separate read-only viewer bridge](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/adapters/authority_viewer.py#L11-L46)
that consumes authority MCP for bounded search, inspect and inventory, not the
full SQLite dashboard API. Startup verifies the mapping and pins the cluster and
index UUIDs before accepting requests. It refuses if the index is missing,
incompatible, or built for another model, dimension or scope.

Admission limits still apply: `--max-requests` (1–256, default 32),
`--max-body-bytes` (default 1 MiB) and `--body-timeout` (default 10 seconds).
`--db` and non-loopback `--host` are rejected. To fence new requests and let
active calls finish within a deadline on SIGINT/SIGTERM, opt in with
`--drain-on-exit`. `--drain-timeout-ms` bounds each drain window;
`--shutdown-timeout-ms` sets the total supervisor deadline. If forced shutdown
cuts off a response, inspect authoritative state before retrying the mutation.

## Verify: handshake, health, CRUD and readback

Do not treat a connection, initialization or `memory_health` as proof that
embeddings and recall work. Run this probe from the MCP host against a disposable
evaluation index only. The fixed example request ID cannot be reused after the
record has been corrected or forgotten. The following stdlib
script performs the MCP handshake, lists the advertised tools, checks health,
and walks a synthetic record through create, inspect, search, correct and
forget. It reads tokens from the environment and never prints them.

```bash
python - <<'PY'
import json, os, urllib.request

BASE = "http://127.0.0.1:15301/mcp"
READ = os.environ["PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN"]
WRITE = os.environ["PALIMPSEST_OPENSEARCH_AUTHORITY_WRITE_TOKEN"]

def rpc(method, params, token=READ, ident=1):
    body = {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}
    request = urllib.request.Request(BASE, data=json.dumps(body).encode(), headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(request, timeout=15) as response:
        document = json.load(response)
    if "error" in document:
        raise RuntimeError(document["error"])
    return document["result"]

def call(name, arguments, token=READ):
    result = rpc("tools/call", {"name": name, "arguments": arguments}, token)
    if result.get("isError"):
        raise RuntimeError(result)
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])

print(rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                         "clientInfo": {"name": "authority-probe", "version": "1"}})["serverInfo"])
print([tool["name"] for tool in rpc("tools/list", {})["tools"]])
print(call("memory_health", {}))

created = call("memory_remember", {
    "content": "Cedar | step:0 | Verify backup",
    "source": "onboarding-fixture",
    "request_id": "authority-smoke-1"}, WRITE)
ident = created["id"]
print(call("memory_inspect", {"id": ident}))
print(call("memory_search_hybrid", {"query": "Cedar", "limit": 5}))
print(call("memory_correct", {
    "id": ident, "content": "Cedar | step:0 | Verify restore",
    "source": "onboarding-fixture", "expected_revision": 1}, WRITE))
print(call("memory_forget", {"id": ident, "expected_revision": 2}, WRITE))
print(call("memory_search_hybrid", {"query": "Cedar", "limit": 5}))
print(call("memory_search_hybrid", {"query": "Unknown", "limit": 5}))
PY
```

Expected results:

- `memory_health` reports `memory_backend: opensearch`, `authoritative: true`,
  the schema, scope and embedding dimension.
- The core tools are `memory_health`, `memory_usage`,
  `memory_search_hybrid`, `memory_browse`, `memory_inspect`, `memory_remember`,
  `memory_correct` and `memory_forget`.
- `memory_remember` returns the new ID and revision 1; `memory_inspect` returns
  the same content.
- The first search returns the record; after the correction the record reports
  revision 2; after forget, search returns no eligible results and inspection
  refuses.
- The unrelated query returns an empty result set with
  `retrieval_status: insufficient_evidence`, not a fabricated match.

A write is acknowledged only after the configured shard copies are active, a
refresh has completed, and a readback matches the returned sequence number,
primary term and stored source. If the client sees a timeout or an unconfirmed
outcome, do not blindly retry with a new `request_id`. Call `memory_inspect`
with the original ID, or `memory_forget_receipt` with the original ID, expected
revision and `request_id`, before deciding. That receipt tool is read-only and
never tombstones on a missing or invalid receipt.

For a restart check, create a separate synthetic record with a distinct source
and query term, and leave that record active until the check finishes. Restart
the process, run `memory_health`, and verify recall of the surviving fixture
and suppression of the forgotten fixture. Then forget the surviving fixture
using its inspected revision. That checks process startup against the pinned
index; it does not prove cluster reboot survival or snapshot restorability.

## Tool and lifecycle reference

The MCP tools map to native index operations: create-only `PUT /<index>/_create/<id>`,
current document `GET /<index>/_doc/<id>`, revision-guarded
`PUT /<index>/_doc/<id>`, and candidate `POST /<index>/_search` followed by
realtime `POST /<index>/_mget`. Forget is a guarded document replacement,
not an OpenSearch `DELETE`.

| Tool | Role | Important bounds and behavior |
| --- | --- | --- |
| `memory_health` | read | Verifies mapping, model, scope and cluster/index identity |
| `memory_search_hybrid` | read | `limit` 1–20; `prefetch` caps at 8. Current recall excludes exact `source=canary` during candidate collection and readback. Point and interval recall check the source of the exact selected revision, not the current tip. Prefetch restricts eligible categories in both modes. These recall rules do not change direct inspection or retention. Query ≤ 4096 characters; ordinary current queries over 1024 characters use up to five bounded chunks; abstains when nothing is eligible. Point and interval rows state the retained interval that admitted them as `t_valid`/`t_invalid`, and interval rows add `temporal_filter` (`overlap_start`, `overlap_end`, `bounds: "[start,end)"`, `evidence_policy: "independent_fact"`). SQLite also echoes its retention-evaluation instant there; the authority omits that clock so an identical read stays byte-identical. `include_evidence_references: true` with a temporal selector adds a reference-only `temporal_evidence_references` block (policy `already-recalled-revision-v1`, `bodies: false`); bodies never leave the exact-current `memory_evidence_read` surface |
| `memory_usage` | read | Content-free counters for recall, searches, reads and writes; rolling hour/day and since restart. |
| `memory_browse` | read | `limit` 1–25; `offset` 0–1000; newest-first active records only |
| `memory_inspect` | read | Returns the current active revision; a forgotten record refuses |
| `memory_temporal_normalize` | read | Read-only explicit period/transition proposal with the same arguments and output as the SQLite tool. Proposes `start`/`end`/`kind`; never changes validity. Date ranges require an IANA timezone and ambiguous prose stays unresolved. Performs no index read, so a degraded cluster still answers; `now` is typed as a string, so omit it rather than sending an explicit null |
| `memory_remember` | write | Content ≤ 4096 chars; source ≤ 256 chars; category must be supported; stable `request_id` makes creation retryable |
| `memory_correct` | write | Requires `expected_revision`; compare-and-swap; increments revision |
| `memory_forget` | write | Requires `expected_revision`; writes a payload-free tombstone; increments revision. Optional `request_id` commits a content-free operation receipt atomically with the tombstone and first reserves that ID in an atomic claim document authority-wide within the scope, so concurrent or sequential reuse on another target fails closed |
| `memory_forget_receipt` | write credential, read-only | Requires `id`, `expected_revision` and `request_id`; validates the exact authenticated actor, scope, target, expected/result revisions, request ID and receipt digest. Returns the confirmed tombstone receipt, never writes or tombstones on a missing/invalid receipt, and appends no mutation audit event |
| `memory_correction_history` | read | Retained correction edges, actor and `field_diff` excerpts for one record |
| `memory_conflict_explain` | read | Compares two exact scoped claims, reports any recorded decision, and never selects a winner |
| `memory_conflict_review` | read | Bounded nomination of similar current claims for review; records nothing |
| `memory_conflict_history` | read | Scoped conflict decision events for one claim pair in recorded order |
| `memory_conflict_resolve` | write | Reviewed decision (`winner`, `authority_label`, `confirmed=true`, `reason`, `citations`, both `source_hashes`, `request_id`). Requires the v4-conflict generation and a write credential; the losing claim is withheld from recall, exact replay returns the stored decision, and stale evidence refuses |

With the native credential registry, `memory_search_hybrid_page` returns a
process-local snapshot of at most 20 current results. On continuation, repeat
`query`, `limit`, `negative`, and `prefetch` with `next_cursor` under the same
credential. A continuation is refused if any snapshot member is no longer
eligible, even when its revision is unchanged and only its validity window
has ended. An expired cursor is also refused. Start a new snapshot rather
than combining old and new pages.

An invalid continuation returns an MCP tool error with
`structuredContent.error.code: cursor_invalid` and a `cursor-restart-v1`
instruction to discard previous results. The Python client raises
`AuthorityCursorError` (a subclass of `AuthorityClientError`) for a valid
restart instruction. It never retries automatically. If the caller chooses to
restart, issue a fresh request without a cursor and use only the new pages.
Other failures and legacy servers without this instruction still produce a
generic `AuthorityClientError`.

Paging uses ordinary recall unless `prefetch: true` is requested. The prefetch
mode applies native category restrictions and does not enable temporal paging.
Before requesting it, `AuthorityClient.search_hybrid_page(..., prefetch=True)`
requires `memory_health` to confirm the configured authority and read role and
return `search_hybrid_page_prefetch: true`. Each prefetched page must then
return `prefetch_applied: true`. If either confirmation is absent, the client
refuses rather than accepting an ordinary page. Ordinary requests omit the
prefetch argument for compatibility with older servers.

Lifecycle in this mode is deliberately small:

1. `memory_remember` writes an active document at revision 1. The text, source,
   category, entity keys, model and vector are committed in one document. The
   vector is computed before the write; an embedding failure aborts the
   operation with no partial document.
2. `memory_correct` reads the current revision, checks it equals
   `expected_revision`, writes the new content and vector with
   `if_seq_no`/`if_primary_term`, and returns revision `n+1`. Prior revisions
   are available in the `history` field of `memory_inspect`, not ordinary
   search or browse. On an older authority index, run `--initialize-authority`
   explicitly to add the history field before starting the updated service.
   Revisions overwritten by older versions cannot be reconstructed. Corrections
   that would exceed the 48 KiB per-record history budget are refused rather
   than silently dropping an older revision; forgetting remains available.
3. `memory_forget` performs the same compare-and-swap and writes a payload-free
   tombstone (scope, `state: forgotten`, `revision` and `updated_at`). With an
   optional `request_id`, it first creates a deterministic internal claim
   document (`state: forget_claim`) with one atomic `_create`, then the same
   tombstone document write stores a content-free operation receipt bound to
   the authenticated actor, operation, scope, target, inspected revision and
   resulting revision. The tombstone and its receipt still share one write and
   no crash window; the claim is not a receipt, and a crash before the
   tombstone leaves no confirmed receipt (read-only reconciliation refuses and
   never tombstones). The claim reserves the request ID authority-wide within
   the namespace/workspace, so concurrent or sequential cross-target reuse
   fails closed with at most one target mutated. An authorized matching replay
   after restart returns the same confirmation without a second mutation;
   mismatched payloads, actors, scopes, newer revisions or unrelated targets
   refuse with the same generic error. Use `memory_forget_receipt` for
   read-only recovery after an unknown outcome: it validates the exact binding,
   never tombstones a missing/invalid receipt, and appends no mutation audit
   event. Forget receipts use the existing v0.20.0 `retention_request_id` and
   unindexed `retention_receipt` fields, distinguished by state and receipt
   version; no forget-specific mapping upgrade is performed. A pre-release
   index already carrying extra `forget_request_id` or `forget_receipt`
   mapping fields is not compatible with v0.20.0 and is rejected, not silently
   altered. The tombstone prevents ordinary recall and inspection. It is
   **not** proof of erasure from OpenSearch segments, replicas, snapshots or
   backups.
4. `memory_browse` and search filter to `state: active` and the current model,
   reread current documents with realtime `_mget`, and reject stale versions.

When browsing, follow `next_offset` until it is `null`; a page can be empty
after stale hits are dropped and still have a next offset. Offsets are not a
stable snapshot and cannot guarantee complete enumeration across writes.

Writes require all configured shard copies to be active. A yellow index (for
example, a single-node cluster configured with replicas) therefore refuses
writes. Search refuses timed-out or failed-shard results, and search and browse both
refuse incomplete realtime readback. A partial response is not success.

`request_id` is hashed with the namespace and workspace to derive the document
ID. Replaying the same ID with the same content/source/category returns the
original revision-1 record. Reusing it with different content, or after the
record has moved past revision 1, refuses. Use a new request ID only for a new
intended creation. For `memory_forget`, an optional `request_id` is instead
hashed into the tombstone's operation receipt together with actor, operation,
scope, target and revisions, and reserved by one atomic claim document. The
exact authorized request confirms the original deletion once; reusing that ID
for another target, even concurrently in the same actor and scope, or with any
changed binding refuses, leaving at most one target mutated. A crash after the
claim but before the tombstone leaves no confirmable receipt and no
unrequested tombstone. Callers without a request ID keep the legacy tombstone
shape and cannot reconcile an ambiguous response this way. Hermes requires
both the receipt-bearing `memory_forget` schema and the read-only
`memory_forget_receipt` capability before sending the first `memory_forget`;
it recovers an interrupted response with that read-only call only. Older or
unsupported authorities remain unconfirmed with no second mutation fallback.

## Retrieval behavior

Recall is not a single vector lookup. A query longer than 1,024 characters
(up to the 4,096-character ceiling) is first split at paragraph, line,
sentence and word boundaries into at most five bounded chunks of at most
1,024 characters each. For the query, or each chunk, the server:

1. embeds the text with the pinned model;
2. runs a lexical `match` on `content`, a k-NN search on `vector`, and, when
   entities are present, an entity-key filter — all restricted to the current
   namespace, workspace, active state and model;
3. rereads every candidate by ID with realtime `_mget`, discards documents whose
   sequence number or primary term changed, and revalidates shape, scope,
   vector and revision;
4. applies admission: a current lexical hit or actual entity overlap can
   qualify a candidate. Otherwise it needs both a k-NN hit current at
   readback and a recomputed cosine score of at least `0.70`;
5. fuses the surviving rows with BSC and scores them as 30% lexical rank, 40%
   embedding cosine, 20% BSC similarity and 10% entity overlap.

Each retrieval leg asks for at most `min(24, limit * 3)` candidates. For a
chunked query, per-chunk survivors are merged by strongest score per document
revision and re-read once more after the fan-out, so an early chunk cannot
resurrect a revision corrected or forgotten while a later chunk was searched;
repeat mentions do not add score. The weights, semantic floor and window are
provisional. An empty eligible set yields
`insufficient_evidence`; an unavailable embedding service, incomplete search or
failed BSC scoring yields an error, not the same empty result. Health, browse,
inspect and forget do not compute embeddings. There is no threshold setting,
historical `as_of` query, query-expansion policy, retention filter or candidate
review. A record visible in browse may not rank or qualify for a particular query.

## Storage choice and capacity planning

**SQLite mode** keeps the entire authority in one local file. It is easy to
operate, supports the full feature set, and has an application-level recovery
drill. Keep it on local storage; do not place the database on NFS or a shared
NAS mount. Backups, schema migrations and key sidecars are part of that mode's
operating model.

**OpenSearch authority** trades that simplicity for a remote, replicated
system of record. It is appropriate only when the cluster already exists, its
operators understand shard/replica health, TLS and snapshots, and the reduced
tool surface is acceptable. There is no local copy: if the index is lost and no
snapshot exists, the memory is lost.

Capacity notes:

- One index serves one namespace/workspace. Provision a new index per scope;
  do not multiplex scopes in one index.
- Every active document carries a full vector. Budget for its representation
  in document source and for HNSW index overhead. Measure with your model
  dimension and record sizes.
- Forgotten records remain as tombstones. The application does not compact
  them, reindex, or reconcile old snapshots. Do not discard tombstones without
  accounting for forgotten records and the loss of creation replay protection.
- Replica count affects write availability: `wait_for_active_shards=all` means
  a degraded replica blocks writes. For a disposable single-node evaluation,
  zero replicas may be appropriate; for production, align replicas with the
  cluster's actual node count and failure policy.
- The embedding endpoint is write-critical **and** read-critical: both
  `memory_remember`/`memory_correct` and `memory_search_hybrid` compute a
  vector. An embedding outage does not degrade to lexical-only search.
- Changing the embedding model or dimension requires a new index and complete
  re-embedding. There is no in-place model migration.

## Backup, restore and index lifecycle

Application-level `palimpsest.recovery_drill` is SQLite-specific and does not
back up this mode. Use OpenSearch's snapshot repository for the authoritative
index, protect the repository credentials separately, and test a restore into
an isolated cluster or a new index. A snapshot is not verified merely because
it completed.

Before pointing a new process at a restored index, confirm:

- the mapping `_meta` schema, model, namespace and workspace match the serving
  arguments;
- the dimension and `knn_vector` mapping match the configured embedding model;
- the index has no aliases or required routing;
- the expected documents, revisions and tombstones are present;
- positive and negative recall work from a fresh process.

Restoring a snapshot can reintroduce records forgotten after the snapshot was
taken. Reconcile post-snapshot corrections and forgets before promoting a
restore. A tombstone in the current index is not a retroactive erasure order for
older snapshots, replicas or backups.

The live recovery tests also restore scoped credential and audit indexes into
separate indexes. A credential rotated before the snapshot stays rotated, but
rotations and revocations after the snapshot must be reconciled before serving.
The restored audit chain retains its event hashes. An existing signed checkpoint
is tied to the original index identity and is not valid against the restored
index; verify the recorded head and issue a new checkpoint for the new identity.
This is not a coordinated restore of every optional index and sidecar.

Index recreation is an operator action, not a tool. There is no `memory_*` tool
to delete, reindex, resize or change mappings. If the index or cluster UUID
changes under a running process, the process refuses; restart only after you
have verified what changed and why.

## Troubleshooting

| Symptom | Likely cause and safe check | Do not |
| --- | --- | --- |
| Startup: requires URL, INDEX and DIMENSION | Missing core environment | Guess an index or dimension; fix the configuration |
| Startup: requires embedding endpoint and model | `REMOTE_GPU_EMBEDDING_URL`/`MODEL` absent | Start without embeddings; every write and search needs them |
| Startup: unknown OpenSearch authority setting | A misspelled `PALIMPSEST_OPENSEARCH_AUTHORITY_*` key | Ignore it; remove or correct the key |
| Startup: remote authority requires TLS and credentials | Remote URL is HTTP or has no auth | Relax TLS; configure HTTPS and a scoped identity |
| Startup: index not found / schema, model or scope does not match | Wrong index, or index built for another model/scope/dimension | Edit the mapping or delete data to silence it; create/verify the correct dedicated index |
| Startup: index settings do not match | Aliases, required routing, k-NN disabled or derived source enabled | Reuse an alias or legacy vector index |
| Runtime: index or cluster changed | Someone recreated/swapped the index or failed over to a different cluster | Continue serving; stop, inspect, then restart deliberately |
| HTTP 401 on every call | Missing/duplicate `Authorization`, non-Bearer scheme, wrong token, or wrong workspace binding | Borrow another profile's token or add a second auth header |
| HTTP 403 `scope is server-controlled` | A client sent `x-palimpsest-*` headers | Spoof scope; let the server derive it |
| HTTP 403 `loopback transport required` | Request arrived through a proxy or non-loopback interface | Expose the MCP port; use an approved local relay |
| HTTP 503 `overloaded` | Admission ceiling reached | Raise `--max-requests` without measuring; retry writes blindly |
| Tool error: write credential required | Used the read token for a mutation | Provision the write token for that client role |
| Tool error: revision conflict | Another writer changed the record | Retry with a guessed revision; inspect first |
| Tool error: write could not be confirmed | Ambiguous network or acknowledgment outcome | Retry with a new `request_id`; inspect the original ID first |
| Tool error: unsupported operation or arguments | Tool not in the authority surface, or extra arguments | Expect SQLite-only operations here |
| Write refused, index yellow | A configured replica is unassigned | Ignore it; restore shard health or adjust replicas deliberately |
| Search is empty but browse has records | Query did not retrieve eligible candidates, or candidates changed before readback | Treat browse as proof of relevance or weaken admission |
| `--db` rejected | Authority mode never uses a SQLite database | Add a database path; remove the flag |
| `--drain-on-exit` rejected | Not serving on POSIX, or combined with an offline operation | Assume graceful drain; verify in-flight writes by inspection |
| Embedding timeout | Remote embedding host slow/unreachable/TLS failure | Treat the write as successful; it is aborted and unconfirmed |

Error messages are intentionally fixed and content-free. They should not echo
tokens, endpoints or record text. If a message includes a secret, treat that as
a bug and rotate the exposed credential.

## Limitations and migration

### No full SQLite parity

| Capability | SQLite mode | OpenSearch authority |
| --- | --- | --- |
| Active record CRUD | Yes; SQLite transactions and correction lineage | Yes; correct/forget require `expected_revision`. Separate records are not updated atomically. |
| Hybrid recall | Lexical, BSC and entity; optional embedding rerank of admitted candidates | Lexical, k-NN and entity candidate retrieval, then BSC fusion with provisional weights |
| Browse and inspect | Yes | Yes, bounded |
| Request-ID replay | Yes | Creation and current-revision correction replay are supported; semantics and scope differ from SQLite. |
| Capture turns and review candidates | Yes | Opt-in candidate tools, actor-scoped capture consent, and separate review. Approved candidates can enter ordinary hybrid recall. This does not establish automatic Hermes capture. |
| Evidence records, provenance graph, stale revalidation | Yes | With `--authority-evidence-index`, current hybrid recall filters evidence by returned record ID before checking up to 100 candidates against the exact revision and content. Older evidence indexes require OpenSearch derived-field search. Review is a one-shot, audited approved/rejected decision bound to the authenticated scoped reviewer identity; caller-supplied provenance metadata is never a verdict, and rejection suppresses the provenance edge. No historical graph. |
| Revision history | Yes | New corrections record lineage, actor and optional request ID in the same conditional write. Exact per-record replay works while the corrected revision remains current. Exact audit metadata lookup is opt-in. History is withheld after expiry or forget; older snapshots are not reconstructed as ledger events. |
| Temporal recall | SQLite eligibility and ranking policies | Bounded vector-candidate recall via `as_of`, `overlap_start`, or `overlap_end` for revisions with stored validity and embeddings |
| Literal BSC associations and sequences | Yes | Opt in with `--authority-literal-bsc-index`. Linked projections require a current source. Strict mode adds admin-attested support and visibility checks for linked projections only. Literal associations and sequences default to 8,192 dimensions. Both MCP surfaces advertise 256–65,536 dimensions, matching the shared encoder’s minimum; direct SQLite backend calls can accept larger widths. Pagination is not a snapshot. |
| Retrieval attribution | Yes | Opt in with `--authority-attribution-index`, `--authority-attribution-key-file` (a private file with 32 raw bytes), and native credentials. Receipts and feedback are owner-scoped. Current, point-in-time, and half-open interval retrieval receipts are available; every receipt binds the canonical selector and exact retained revision. |
| Retention preview/execute and expiry | Yes | Bounded preview and per-record conditional writes; partial batches are reported, not rolled back |
| Hermes durable memory documents | Partial | Optional `--authority-memory-documents-index` exposes authenticated `memory_document` and `memory_doc_sync` for `MEMORY.md` / `USER.md` in a dedicated OpenSearch index. Reads/writes are owner-scoped; writes verify strict base64 UTF-8 bytes, SHA-256, expected revision and conditional OpenSearch revision before readback. The owner-keyed snapshot is replaced with one conditional write. On authenticated readback, OpenSearch derives `entries` and `entry_count` from the verified snapshot using the same splitter as SQLite; no mapping change or reindex is required. Index creation is explicit via `--initialize-authority`. Ordinary hybrid recall stays owner-private by default; add `--authority-memory-documents-compatibility sqlite-global-v1` to opt the same sync into SQLite-global workspace recall, where paragraphs become ordinary `document:<name>` entries (`user_pref` for `USER.md`, `general` for `MEMORY.md`), replacement withdraws removed paragraphs, and each owner's entries are keyed separately so one owner's withdrawal cannot withdraw another owner's. A refused document write rolls the recall view back to the previous snapshot. SQLite `doc_sync` rejects blank base64, so an empty snapshot withdrawing every entry is a native contract rather than a literal SQLite replay. There is no SQLite fallback or automatic turn capture. |
| Scoped audit chain and checkpoints | Yes | Opt in with `--authority-audit-index`. For signing and anchored verification, configure matching Ed25519 PEM files with `PALIMPSEST_AUDIT_SIGNING_KEY` and `PALIMPSEST_AUDIT_VERIFY_KEY`. The signing file must be owned by the server user and not accessible to group or others. Signing requires a native registry admin; audit appends are not atomic with memory writes. |
| SQLite schema migrations | Yes | Not applicable; mapping is fixed |
| Credential provisioning/rotation API | Yes | Opt-in native registry via `--credential-registry-index`; offline `--bootstrap-admin` requires `--admin-agent` and `--admin-deployment` and returns a credential once on stdout. Protect that output. Static tokens remain the default. |
| JSON HTTP `/v1/dispatch` and full viewer backend | Yes | Optional in-process JSON supports health, opt-in current browse, and opt-in exact revision metadata, not the full SQLite dispatch surface. The separate read-only MCP viewer bridge is not a full viewer backend. |
| Supervised drain | Yes | Opt in with `--drain-on-exit` on POSIX. New calls are refused and active calls get bounded time to finish. Forced exit can leave write outcomes unknown. |
| Hermes built-in/background memory flows | Yes, against SQLite | The native store is separate from automatic capture. The pinned CLI is gateway-backed and supplies author attribution on human turns. The callback rejects that metadata rather than treating it as capture authorization. No automatic CLI, gateway, TUI, or general background capture is supported at this pin. |
| Derived vector projections | Yes | Not used; the vector is authoritative |

The native Hermes provider does not persist the raw transcript or tool output
through turn capture. Attaching an MCP client alone does not install the Hermes
provider or enable capture. See the Hermes integration's setup instructions for
scope, credentials, and workflow limits.

### Public-only operation classification

The registration inventory reports 157 public MCP tools that have no same-name
authority registration. A name difference is not a missing capability: the
authority registers several operations without the public `memory_` prefix, and
several public operations map to a deliberately different authority contract.
[`contracts/ac4_surface_classification.json`](https://github.com/starhound/palimpsest-memory/blob/feat/opensearch-sqlite-parity/contracts/ac4_surface_classification.json)
therefore traces every one of the 157 registrations to its canonical operation,
dispatch owner, defining handler and source line, SQLite tables or process
state, and either the authority tool that covers it or the evidence-backed
non-goal subsystem. Regenerate or verify it with:

```bash
python scripts/ac4_surface_classification.py --check
```

The contract is enforced by `tests/test_ac4_surface_classification.py`; a stale
contract, an untraced handler, or a registration without a verdict fails the
suite. The current classifications are:

| Class | Registrations | Meaning |
| --- | --- | --- |
| `authority_equivalent` | 17 | Same canonical operation on the authority surface, sometimes under a different MCP tool name; selected only when the authority server runs |
| `authority_conditional` | 2 | Implemented only when `memory_documents` is configured (`memory_document`, `memory_doc_sync`) |
| `authority_substitute` | 5 | The user intent is served by a different, bounded authority contract: `search` -> `memory_search_hybrid`, `search_page` -> `memory_search_hybrid_page`, `retrieval_attribution` -> `memory_retrieve_with_attribution`, `ingest_turn` and `candidate_enqueue` -> `candidate_capture` |
| `local_subsystem_non_goal` | 133 | The handler owns SQLite-only state or local process state with no authority service; listed by subsystem below |

The 133 non-goal registrations resolve to eleven traced subsystems: code index
(`code_*` tables), research layer (clarifications, episodes, learning,
consolidation), improvements layer (prospective memory, intent routing,
usefulness ledgers), local sessions and pins, working memory, preference
lifecycle, memory lifecycle/trust/rehearsal/staleness/entity identity/filtered
audit, SQLite BSC projection bookkeeping, the candidate review workflow
(batch proposal, duplicate groups, explanation, retry, reviewer approval),
source connectors (registration, ACL, Git refresh, upload preview), local
Service/admin features, and the compound canary status tool. These are not
advertised on any OpenSearch service or client surface. Excluding them is an
explicit scope decision, not a claim that SQLite and OpenSearch behave
identically.

The authority server never constructs a SQLite `Store`
(`tests/test_opensearch_authority_mcp.py::test_authenticated_crud_is_sqlite_free_and_fail_closed`
patches `sqlite3.connect` to fail), so a non-goal cannot silently execute
SQLite work in authority mode; the operation is simply absent or refused.

### Same-name schema differences

Five shared tool names have different input schemas. They are resolved
semantically, not by copying one schema over the other, in
[`contracts/ac4_shared_schema_semantics.json`](https://github.com/starhound/palimpsest-memory/blob/feat/opensearch-sqlite-parity/contracts/ac4_shared_schema_semantics.json):

- `memory_correct`, `memory_forget` and `memory_set_retention` require
  `expected_revision` on the authority so a concurrent correction cannot be
  overwritten or forgotten under a stale handle. SQLite reads the current row
  inside its transaction; its public schema stays unchanged. The typed client
  exposes only the revision-guarded form.
- `memory_retention_preview` uses backend-specific policy version strings. The
  authority validates `opensearch-retention-v1` and refuses any other value
  before selecting candidates, so a SQLite preview hash cannot be replayed.
- `memory_search_hybrid` exposes a validated subset of controls (limit <= 20,
  relationship, typo, temporal and prefetch). Policies the authority cannot
  enforce are absent and fail tool validation instead of being ignored.
  `AuthorityClient.search_relationships()` and `search_typos()` require the
  server's per-response mode confirmation.

Two further differences appear only with opt-in subsystems. The authority
`memory_audit_verify` does not accept a caller-supplied `public_key`; trust is
fixed by server configuration. `memory_evidence_append` requires the exact
`id`, `source_id`, `source_hash`, `source_version` and `request_id` so evidence
is bound to the current authoritative revision instead of caller-asserted
provenance. Both are listed in the opt-in inventory report.

The typed client covers every registered authority tool except eleven
explicitly raw-only operations that need an admin credential, a
principal-bound source binding, or the confirmed gateway capture consumer
(`palimpsest/authority_client.py:RAW_ONLY_AUTHORITY_TOOLS`), plus the two
conditional Hermes document tools. A registration that is neither typed nor
declared raw-only fails the suite.

### Hermes capture contracts

The repository-side gateway consumer exists (`GatewayTurnCapture` in
`integrations/hermes/authority.py`, default off per profile) and refuses
malformed or unconsented completions. It cannot be invoked through the pinned
Hermes host because that host base has no receipt-bearing committed-turn hook.
Exact source evidence at Hermes `a428f5344f777ccafe389c79d5b09384abef1437`:

| Host path | Observed contract |
| --- | --- |
| `agent/memory_manager.py:486-519` | `sync_all` submits `provider.sync_turn` to a background worker and returns no durable receipt; a caller cannot distinguish committed, failed or still-pending capture |
| `agent/conversation_loop.py:1380-1394` | `_notify_context_engine_turn_complete` calls `on_turn_complete` fail-open with copied messages; delivery is not bound to a capture receipt |
| `gateway/run_inbound_hooks.py:63` | `post_gateway_admission` is offered once at ingress, before the turn commits |
| `gateway/stream_consumer_transport.py:494-525` | Telegram `_first_send` treats transport success as completion and never checks a capture receipt |

The provider now consumes the additive host contract that closes that gap
(`hermes.committed_turn.v1`, implemented in the Hermes tree at
`9903903a6c903ec9bdf55aa035513e714d2e9b5e`). `PalimpsestProvider` declares
`committed_turn_capture_api_version = 1` and implements
`on_committed_turn(envelope)`. The host emits only after the exact
user/assistant pair is durably committed and the final delivery is confirmed;
the provider revalidates the schema version, the exact input bytes against
`input_sha256`, the assistant digest, two distinct row ids, the profile, the
registration generation, the request identity, the surface and
`delivery.confirmed`. On success it reads `capture_consent_inspect` with the
profile's own write credential and writes exactly one
`candidate_capture_automatic` candidate whose content is a digest-bound turn id
and whose only fact is the extracted `remember that …` statement — never the
turn text, the assistant reply, a locator or a credential. Replays keyed by
`replay_id` are idempotent within the provider instance, a changed payload under
the same replay id is refused, and a stale generation or unverified write is
reported as refused, not success. A host that predates the contract simply never
calls the callback, so older hosts are unaffected.

Surfaces the host contract does not cover remain explicit: TUI capture has no
display-ack receipt, restart replay of a settled admission emits no capture,
and decorated/footer deliveries are refused rather than guessed. Capture is
still off unless the scoped writer holds an explicit current consent grant.


### Exact audit revision metadata

Add `--authority-exact-revision-metadata` when serving MCP with
`--storage-backend opensearch` to register `memory_select_retained_revision`.
An authenticated reader can call it with `id` and a positive integer `revision`.
It returns metadata and the content digest, not the snapshot text, vectors, or
evidence bodies. It never substitutes the latest revision for a missing one.
A retained revision that opened and closed at the same instant remains
selectable here, but is excluded from temporal recall. The lookup does not
expose historical evidence or attribution.

The same MCP opt-in also registers the read-only
`memory_select_correction_edge` tool. Pass a memory `id` and a committed
`event_id` from `memory_correction_history`. The response contains only the
versioned edge, its event ID, and the exact `before` and `after` revision
selectors for that memory. Both endpoints must still be retained; it does not
reconstruct missing endpoints. The loopback `AuthorityClient` exposes
`select_correction_edge(id, event_id=...)` and confirms scope and read role
before sending the selectors. It refuses unbound responses and does not fall
back to another operation or backend.

The transport-independent `OpenSearchService` likewise requires explicit
`enable_exact_revision_metadata=True` at construction for
`select_retained_revision`. With the option off, both dispatch spellings
return `unknown_operation` for an authorized principal. Correction-edge
selection is MCP-only; it is not part of trusted dispatch or the JSON adapter.
The service does not register a JSON HTTP listener.

With native retrieval attribution enabled, an authorized writer can pass `as_of`
to `memory_retrieve_with_attribution` as an explicit-offset timestamp. The
receipt binds the canonical UTC instant and exact retained revision. Equivalent
offsets replay the same receipt. The response confirms the canonical `as_of`
even when no evidence qualifies. Omitting `as_of` or sending JSON `null`
preserves the current-retrieval response and receipt format. Historical
eligibility is rechecked before committing a receipt
and again before returning content. A concurrent change can leave a committed
receipt without a delivered result.

Pass `overlap_start` and/or `overlap_end` instead of `as_of` for a half-open
`[overlap_start, overlap_end)` attribution. Bounds require explicit UTC offsets,
cannot be combined with `as_of`, and must name a non-empty interval. The receipt
binds both canonical bounds and the exact retained revision that overlapped the
interval, and the response confirms the canonical bounds even when no evidence
qualifies. Interval eligibility is rechecked before committing a receipt and
again before returning content, so a concurrent correction can leave a committed
receipt without a delivered result. SQLite `retrieval_attribution` accepts the
same two optional bounds and applies the same rules.

A shared SQLite and disposable OpenSearch test checks both sides of a
microsecond correction boundary, interval selection on either side of the
boundary, empty-interval abstention, and stable receipt replay for
offset-equivalent selectors. SQLite names the selected fact ID, while OpenSearch
names the record ID and exact retained revision. This verifies those cases, not
receipt interchange or full attribution parity.

The Python client exposes `AuthorityClient.retrieve_attribution_at(query,
as_of=...)` and `retrieve_attribution_interval(query, overlap_start=...,
overlap_end=...)`. Both require the dedicated write credential and verify the
configured scope and server capability before requesting a receipt. They refuse
missing or contradictory selector confirmation and do not retry or fall back to
current retrieval.

When both native retrieval attribution and exact-revision metadata are enabled,
`memory_attribution_revision(attribution_id)` resolves an owned receipt to the
literal retained revision it names. `AuthorityClient.attribution_revision()` uses
its configured read credential, which must identify the same owner, and binds the
result to the requested receipt and authority scope. The result includes the
record ID, revision, validity metadata, and content digest, never the historical
text, source string, original query, or evidence body. The lookup does not rerun
recall, substitute another revision, or fall back to SQLite. Missing, forgotten,
or expired records and unavailable revisions are refused. The receipt and memory
readbacks cross two indexes and are not atomic.

A cross-cluster snapshot can preserve the attribution and feedback documents
without making them usable on the restored authority. The receipt index pins
the original authority cluster and index UUIDs, and those UUIDs also bind the
receipt IDs, storage keys, and seals. The native service refuses replay on the
restored authority without writing new receipts. Editing mapping metadata does
not migrate existing handles.

For a separately verified, quiescent restore, trusted offline Python code can
construct `OpenSearchRetrievalAttribution.for_recovery(..., binding=...)` with
the original key, source authority UUID pair and receipt index name, and the
exact restored authority and receipt UUID pairs. The binding must come from
operator-verified snapshot custody, not from whatever index responds. This
mode reads only the original owner's sealed receipt and feedback metadata. It
cannot resolve a receipt to restored memory, rerun retrieval, accept feedback,
initialize an index, or be attached to the MCP listener. It is not a live
attribution migration or a proof that restored memory content matches a receipt.

The offline CLI exposes the same read-only operation. With the restored
authority connection configured, set `PALIMPSEST_ATTRIBUTION_RECOVERY_TOKEN`
to an active native registry credential for the original receipt owner, then
run:

```bash
palimpsest-mcp-http --storage-backend opensearch \
  --namespace "$NAMESPACE" --workspace "$WORKSPACE" \
  --credential-registry-index "$REGISTRY_INDEX" \
  --authority-attribution-index "$RESTORED_RECEIPT_INDEX" \
  --authority-attribution-key-file "$ORIGINAL_KEY_FILE" \
  --read-authority-attribution-receipt "$ATTRIBUTION_ID" \
  --authority-attribution-recovery-source "$SOURCE_CLUSTER_UUID" "$SOURCE_AUTHORITY_UUID" "$SOURCE_RECEIPT_INDEX" \
  --authority-attribution-recovery-target "$TARGET_CLUSTER_UUID" "$TARGET_AUTHORITY_UUID" "$TARGET_RECEIPT_UUID"
```

Add `--authority-attribution-feedback-id "$FEEDBACK_ID"` to return that
owned feedback receipt instead. Success prints one JSON object and exits
without opening a listener. A wrong owner, key, or pin exits with no receipt;
the operation never initializes or repairs an index.

### Historical and interval evidence references: parity blocked

Point and interval recall can admit an exact normalized phrase on an already
discovered, eligible revision whose vector similarity is below the usual
threshold. Such a result reports `opensearch-temporal-revision-phrase-v1` and
still requires full query support on that revision. With the default layouts,
the bounded current-text and vector searches must find the record first.

The experimental `PALIMPSEST_OPENSEARCH_AUTHORITY_HISTORICAL_LEXICAL=true`
setting selects a separate `palimpsest-authority-v3-historical-lexical` index.
Use a fresh, dedicated index; this does not upgrade existing indexes in place
and cannot be combined with the operational layout. Corrections and supported
SQLite imports index retained text in the same record as the revision history.
A bounded nested phrase query adds candidates from that text. Integer
microsecond bounds filter the matching revision before the candidate limit;
empty intervals stay auditable but cannot enter phrase discovery. Recall still
checks the exact revision, validity, content, and scope on realtime readback.
Older layouts are unchanged. This does not add broad historical lexical or
hybrid ranking parity, or authorize returning historical evidence references.

The experimental `PALIMPSEST_OPENSEARCH_AUTHORITY_CONFLICT_RESOLUTION=true`
setting selects a separate `palimpsest-authority-v4-conflict` index. Use a
fresh, dedicated index; this does not upgrade existing indexes in place and
cannot be combined with the operational or historical-lexical layouts. The
generation adds only reviewed conflict state to the document: `conflict_status`
and `conflict_group` keyword fields, `conflict_members`, and a stored-only
`conflict_events` list. Resolution changes that state without touching content,
`revision` or `updated_at`, so it never becomes a content update; recall
withholds `unresolved`, `conflict` and `resolved_alternative` at discovery and
again on readback, exactly as the SQLite reader does. The winner, and every
claim without conflict state, stays recallable. `memory_inspect` still returns
the withheld claim with its `conflict_status`. Both claims are written with
their own conditional update: this is not a cross-document transaction, and a
concurrent correction refuses the resolution instead of guessing.

Point and interval selectors choose memory revisions. Passing
`include_evidence_references: true` alongside `as_of`, `overlap_start` or
`overlap_end` additionally returns reference-only evidence IDs for those exact
revisions; omitting the flag keeps temporal recall without any evidence
references, and current recall keeps `source_provenance`. The MCP regression
`test_mcp_withholds_exact_retained_evidence_without_visibility_policy` still
pins the default-off shape for both point and interval recall.

The visibility policy is `already-recalled-revision-v1`: a caller may learn that
a reference exists only for a revision it already recalled at that selector,
under its own scope and read credential. It is not a new credential role and it
is not a body-read grant. Each edge carries the bound
`record.id`/`record.revision`/`record.content_sha256` and the
`evidence.id`/`evidence.revision`, along with `evidence.stale_status` and
`evidence.review_status`. Bodies, sources, provenance payloads, review
verdict text and body digests never appear; bodies stay behind the exact-current
`memory_evidence_read`. The join behind it
(`OpenSearchProvenance._recall_temporal_graph`) validates retained revision
identity, present-day evidence status, review rejection, staleness and the exact
source binding. Rejected, closed, stale, expired or revision-mismatched evidence
yields no edge. Candidate overflow fails closed: no edges for that page plus
`truncated: true`, so an empty list never proves there is no evidence. The
response is not a cross-record snapshot, and the flag is refused with
`relationship_policy`, `typo_policy`, `expansion_policy`, `normalization_policy`,
`diversity_policy` or `subject_id`.

SQLite accepts the same default-off `include_evidence_references` flag on
`search_hybrid` and returns `evidence.id` plus `evidence.relation` for rows the
caller already recalled, reusing the attested exact-revision lookup. SQLite
stores ID-only evidence links; only links attested at write time to an exact
revision can be surfaced, and a legacy ID-only link is never attributed to a past
revision by inference. Because SQLite's discovery budget returns no references
instead of a partial set, an over-budget lookup is indistinguishable from "no
evidence" there; the native path reports that case as `truncated`. SQLite also has
no evidence review status, so `review_status` is a declared native-only field
rather than a faked parity value.

SQLite's public evidence append still stores ID-only links.
`contracts/operations.py` accepts temporal selectors for recall but only
memory IDs and a relation for evidence links, alongside caller-supplied
provenance. An internal SQLite opt-in can bind a newly inserted link to the
exact revision ID and a digest of its persisted content in the owning write
transaction. Replaying a legacy link does not upgrade it, and caller metadata
cannot supply the binding. The private exact lookup withholds receipts after
expiry or forget, even when the underlying rows remain. Linked evidence still
places the revision on a retention purge hold; withholding is not erasure.

The SQLite recovery drill includes the attestation table in its ordered row
commitments and checks those commitments before publishing a recovered copy.
This does not establish public historical visibility, evidence revocation
policy, reverse discovery, or cross-backend recovery for these receipts. Do not
use the private lookup as an authorization decision.

A shared contract needs an authority-attested revision binding at write time
and a read policy for reference visibility, including who can see an ID after
correction, expiry, forget, or evidence revocation. Existing ID-only links
must not be attributed to past revisions by inference. The SQLite link key
starts with `evidence_id`, not `memory_id`; adding a `LIMIT` to a reverse
lookup would bound the returned rows, not the work. A future implementation
needs an indexed scoped revision lookup, a fixed discovery budget with an
overflow signal, and tests that verify the read plan and fail-closed behavior.
Native discovery already caps candidates with a sentinel hit in
`OpenSearchProvenance._recall_candidates`; it budgets by source ID, so
other revisions can consume that budget. Do not attach the current graph to
historical results or expose the internal temporal join as a fallback.

### Opt-in current relationship recall

Start the loopback HTTP MCP server with `--storage-backend opensearch` and
`--authority-relationship-recall`. This flag is off by default. When enabled,
`memory_search_hybrid` accepts `relationship_policy: {}` to request the bounded
current-only `relationship-v1` mode. Omitting the policy or passing JSON `null`
keeps ordinary recall. A non-null policy must be a JSON object and cannot be
combined with `as_of`, `overlap_start`, or `overlap_end`.

The mode looks for one connected chain of current records with literal entity
links and lexical support. It is not predicate proof, reviewed identity
resolution, or historical traversal. The response includes the returned rows
and ordered `{id, revision}` selectors for each surviving chain. A witness
outside the row limit contributes only its selector, not its content or bridge
labels. The server rechecks every witness before returning a chain; those
per-record reads are not an atomic snapshot. The response reports truncation
when a bound or failed witness revalidation affects the result. This is a
bounded subset of SQLite relationship recall, not full parity.

For Python, `AuthorityClient.search_relationships(query, policy={})` requests
this mode using the configured read credential. The client checks the scoped
authority, confirms that MCP advertises `relationship_policy`, and validates
that the response is a bounded `relationship-v1` packet. A missing capability
or invalid packet raises `AuthorityClientError` without falling back to ordinary
recall or SQLite. `AuthorityClient.search_hybrid(...)` still requests ordinary
recall. These checks do not prove how much work the backend performed.

### Opt-in current typo recall

Start the OpenSearch MCP HTTP server with `--storage-backend opensearch` and
`--authority-typo-recall`. The flag is off by default. When enabled,
`memory_search_hybrid` accepts a `typo_policy` object, for example:

```json
{"query":"terraformingg","typo_policy":{"version":"typo-fallback-v1","terms":["terraformingg"]}}
```

The policy selects one lowercase ASCII word of 5–24 letters from the query.
The server looks for exact current evidence first. If no exact row survives
validation, it checks a bounded set of single-edit forms for the selected word.
The optional integer limits are `candidate_limit` (1–64) and `max_work`
(1–2,000,000); SQLite's `max_sql_steps` is rejected. Passing `null` or omitting
the policy keeps ordinary recall. A non-null policy cannot be combined with
`as_of`, `overlap_start`, `overlap_end`, or `relationship_policy`.

The native path adds `typo_policy_applied: "typo-fallback-v1"` to the search
envelope, including on abstention, and labels admitted rows as `exact` or
`bounded-typo-fallback`. It uses lexical evidence, not vector
ranking or entailment, and its candidate window is not exhaustive. It rechecks
each admitted record before returning it, without promising an atomic snapshot.
Errors do not fall back to ordinary recall or SQLite. This experimental MCP
mode does not establish full retrieval parity.

Python clients can call `AuthorityClient.search_typos("Cedar bakcup",
policy={"terms": ["bakcup"]})`. The client checks authority scope and read
credentials, then checks discovery and requires the execution marker on the
result. An older or disabled server, a missing marker, or invalid evidence
raises `AuthorityClientError` with no retry as ordinary recall. Existing
`search_hybrid(...)` calls are unchanged. The client checks argument shape,
bounds, and whole-word occurrence locally. The server also checks that the
word is substantive and the query has one clause and at most 32 substantive
terms before issuing an OpenSearch query.

### Literal BSC associations and sequences

With the optional literal BSC service enabled, `AuthorityClient` exposes
`bsc_put_association(...)`, `bsc_query_association(...)`,
`bsc_put_sequence(...)`, and `bsc_query_sequence(...)`. The client verifies its
configured authority scope and dedicated write or read role before calling the
respective native MCP tool. Use a stable `request_id` for a retryable put.
Literal association and sequence queries return the native `result` envelope.
When the service is disabled, calls fail rather than falling back to another
backend.

### Strict policy for linked literal BSC projections

Start the OpenSearch MCP authority with `--authority-literal-bsc-index`,
`--credential-registry-index`, and `--authority-literal-bsc-strict-sources`.
A registry admin uses `memory_bsc_set_source_policy` to attest support and
visibility for an exact current memory revision. Use policy revision `0` for
the first attestation; use the returned policy revision for updates. Passing a
null policy revokes admission. A source revision change invalidates the previous
attestation. Linked sources without an eligible attestation are filtered before
scoring and rechecked before results are returned. Private or agent-scoped
attestations require the matching authenticated agent and deployment.

This policy covers linked literal projections, not ordinary memory recall or
unlinked literals. Use a fresh literal BSC index for a strict deployment rather
than sharing it with a legacy-mode server: legacy-mode projections retain their
previous behavior if served without strict mode. Support fields are operator
attestations, not automatically imported SQLite provenance or visibility.

### Operator-managed Git documents

Provision a native `read-write` principal before binding a document source.
Pass `--authority-document-config /path/to/documents.json` and the matching
`--credential-registry-index` to the OpenSearch authority CLI. The config names
approved local repositories, a fixed ref, a dedicated concrete index, and the
exact principal granted access to each source. Use a regular JSON file owned by
the user running the CLI, not writable by group or others. For example:

```json
{
  "repositories": {"notes": "/srv/git/notes"},
  "list_limit": 20,
  "sync_state_dir": "/var/lib/palimpsest/git-sync",
  "sources": [{
    "source_id": "engineering-notes",
    "alias": "notes",
    "ref": "refs/heads/main",
    "index": "palimpsest-engineering-notes",
    "principal": {
      "principal_id": "<ID returned by credential provisioning>",
      "agent": "notes-owner",
      "deployment": "operator",
      "workspace": "default"
    }
  }]
}
```

Initialize the document index once with `--initialize-authority`. To apply a
Git snapshot, set `PALIMPSEST_DOCUMENT_SYNC_TOKEN` from a secret store and run
the same CLI with `--sync-authority-source engineering-notes` instead. Offline
sync requires `sync_state_dir`: a pre-created, maintainer-owned `0700` directory
outside the repository, on a persistent local POSIX filesystem with locking,
atomic rename, and file and directory `fsync`. Use the same directory and user
for every invocation. Preserve the journal and lock files across restarts.

Without a configured Git checkpoint or a saved journal, initial sync requires
an empty dedicated index. The runtime refreshes the exact index, then requires
a complete, exact search total of zero from its primary shards before planning
or writing documents. It does not use replicas to establish emptiness.
The OpenSearch service credential needs refresh permission and unrestricted
visibility of documents in that index; a filtered view is not proof of
emptiness. Keep other writers out during initial sync. The check is not a
writer lock. If the index is populated and the checkpoint is missing, stop and
reconcile the state before choosing a checkpoint; do not guess one.

The journal records the exact base, target, and plan before the first document
write. Sync requires `index.translog.durability=request` (the OpenSearch default).
Do not change index settings during sync or while a checkpoint is pending. The
runtime checks durability before arming a checkpoint, before document writes,
and before confirmation; these checks do not lock index settings or prove that
an earlier asynchronous write reached disk. If settings changed during a sync,
reconcile the index and checkpoint before retrying.

Otherwise, if sync fails or returns no receipt, retry with the original config
and state directory, keeping both Git commits available locally. Only after a
receipt is confirmed should you set `indexed_commit` to the returned
`target_commit` to admit a newer snapshot. The CLI never edits the config. If
the journal or required commits are lost, stop and reconcile the index or
rebuild into a new dedicated index. Writes are conditional per document, not a
batch transaction; a read may see partial progress. If a write response was lost
before refresh, replay does not count the revision as unchanged until a
non-realtime read returns the same document version. If it is not yet visible,
the checkpoint stays pending; retry after the index refreshes. Replay does not
rewrite a matching revision or force an index refresh.

To opt into a versioned local journal, add `--sync-authority-checkpoint-history`
to `--sync-authority-source engineering-notes`. The flag is only valid with
that offline sync action and uses the same credential and JSON receipt. Trusted
Python operators can use `OpenSearchDocumentRuntime.sync_source(..., checkpoint_history=True)`.
The versioned journal keeps up to four distinct confirmed plan receipts, including
while a new plan is pending. These identify verified plans, not invocation counts
or current index state.

Without opt-in, the CLI still uses the legacy format. Once a slot is versioned,
writers without history enabled (including older maintainers) refuse it. Keep
passing the flag on retries and future CLI syncs for that slot, and do not upgrade
slots that must remain writable by legacy maintainers. Preserve the same state
directory and lock. There is no automatic downgrade. Remote history is off by
default.

To inspect history without refreshing, run the offline action with the same
OpenSearch workspace, document configuration, native registry, and
`PALIMPSEST_DOCUMENT_SYNC_TOKEN` used for sync:

```sh
palimpsest-mcp-http --storage-backend opensearch \
  --authority-document-config /path/to/documents.json \
  --credential-registry-index credentials \
  --read-authority-sync-history engineering-notes
```

Use the same namespace and workspace options as for sync if they are not the
defaults. The action exits without serving and cannot be combined with
initialization, bootstrap, sync, or the sync history opt-in flag. It prints one
JSON object with `source_id` and `completed`: up to four receipts, each with
`binding`, `base` (possibly null), `target`, and `plan`. An empty `completed`
array means no confirmed plans. The offline reader refuses a missing or busy
maintainer lock without creating or replacing it. Failures exit nonzero without
a JSON receipt.

Trusted Python operators can call `OpenSearchDocumentRuntime.read_sync_history(principal, source_id)`
with a principal authenticated by the native credential registry. This uses
exact source grants and a write-capable role, verifies the configured index
identity, and reads either journal format under the same maintainer lock. It
returns only confirmed plan receipts, not document content or refresh metrics,
and does not invoke Git or ingest documents. The trusted Python default may
create the local lock file; pass `require_existing_lock=True` to refuse a missing
lock. Reading history may sync the state directory but does not rewrite the
journal or mutate OpenSearch.

To expose confirmed plan history on the scoped HTTP MCP server, set
`"expose_sync_history": true` in the same `--authority-document-config` JSON.
This opt-in requires `sync_state_dir` and adds only `source_sync_history(source_id)`;
it does not expose Git sync, filesystem paths, or alternate scopes. The request's
own native bearer must have a write-capable role and the exact source grant.
The tool reads confirmed receipts in journal order and excludes pending plans.
It refuses a missing or busy maintainer lock instead of creating one, and does
not invoke Git, rewrite the journal, or mutate OpenSearch. Reading nonempty
history may sync the state directory to confirm durability.

Python MCP clients can call `AuthorityClient.source_sync_history(source_id)`
against that opt-in server. The client checks the configured scope with its
write credential and uses the same credential for the history request. It
rejects malformed receipts and does not fall back to another credential or
backend. These receipts describe confirmed plans, not the current index state.

When serving, the granted principal can call `source_documents` and
`source_document`. Neither tool accepts filesystem paths or Git refs. Reads
recheck current ACLs, and withdrawn documents are not returned. The list is
bounded and reports `truncated` when it finds more candidates than the limit.
Git sync is not exposed as a remote write tool. These tools do not make indexed
documents part of ordinary memory recall.

For the scoped OpenSearch HTTP MCP server, set `"expose_sync_status": true`
explicitly in the JSON passed to `palimpsest-mcp-http --storage-backend opensearch
--authority-document-config /path/to/documents.json --credential-registry-index credentials`.
The setting defaults to false and requires `sync_state_dir` when true. It adds
only `source_sync_status(source_id)`; the existing tool schemas are unchanged.
The request's own native bearer credential must have the exact source grant and
an `admin` or `read-write` role. The server does not substitute the offline
sync token or elevate a read credential. No remote sync or history action is added.

The response contains only `source_id` and `confirmed_target_commit`. The latter
is the existing confirmed checkpoint's Git target, or null if no checkpoint is
confirmed or a plan is pending (even if the journal retains older receipts).
The remote reader requires the maintainer's existing lock file. If that lock is
missing or busy, the request fails without creating or replacing a lock file.
From a loopback MCP client, call `AuthorityClient.source_sync_status(source_id)`
with the dedicated write credential configured on the client. It verifies the
writer role and authority scope before requesting status, accepts only the
matching source ID and a full Git commit ID or null, and does not retry or
fall back to another operation. Server opt-in and the source grant still apply.
Trusted Python callers can read it directly via
`OpenSearchDocumentRuntime.read_sync_status(principal, source_id)`; the opt-in
controls MCP registration, not that Python method. The read checks index identity
and uses the journal lock and durability checks. Only a trusted local caller
using the Python method's default may create a local lock file. Neither surface
rewrites the checkpoint, invokes Git, reads documents, or refreshes or mutates
OpenSearch. The result is not live document state, refresh
history, or evidence that document writes were atomic.

To read just the active confirmation without starting MCP, run the same
scoped command and configuration as for offline history, but use
`--read-authority-sync-status engineering-notes` in place of
`--read-authority-sync-history`. It uses `PALIMPSEST_DOCUMENT_SYNC_TOKEN`, the
native registry, and the exact source grant for an `admin` or `read-write`
principal. It checks the configured OpenSearch index identity and does not
require either MCP exposure flag.

The command prints one JSON object with only `source_id` and
`confirmed_target_commit`. With an existing maintainer lock, an absent journal
or pending plan yields `null`, even if older confirmations are retained.
A missing or busy lock, invalid checkpoint, failed durability check, or
failed authorization exits nonzero without a JSON receipt. The command never
creates the lock, invokes Git, reads documents, rewrites the journal, or
refreshes or mutates OpenSearch. It may sync the state directory when reporting
a confirmation. It cannot be combined with history, sync, initialization,
bootstrap, or serving modes, and does not fall back to another operation.

### Migration

The current-record export writes to a dedicated export index. A separate
operator command, [palimpsest migrate sqlite-to-opensearch](backend-switching.md#move-sqlite-facts-to-opensearch), backed by `palimpsest.sqlite_authority_import.import_current_records`,
imports a supported subset of scoped facts into a pre-initialized, dedicated
authority index. It preserves valid intervals and verified linear correction
chains, including historical vectors and correction event metadata. The
private checkpoint records the original SQLite fact and event IDs; SQLite
request receipts do not become native retries. Stop and drain both sets of
writers, prevent new writes until verification finishes, run only one importer,
and use a separate checkpoint path. Dry-run first: it does not write or refresh,
so `search_visible_empty_only` means no documents were visible to search, not
that the destination is empty. An apply, including replay of a completed checkpoint, requires an
operator identity with count/search access to all documents and
`indices:admin/refresh` on the exact dedicated index, in addition to the usual
metadata and document permissions. A fresh apply refreshes the index and
requires a complete zero count before saving a checkpoint or importing.
Before extending an incomplete import, the importer reads every planned ID:
committed rows must match, pending rows may be missing but must match if
present, and unprepared IDs must be absent. It then refreshes the index and
requires the complete count to match the reconciled rows before writing. Final
verification reads every planned ID and refreshes again before counting, so an
unrefreshed unrelated record cannot be overlooked on completed replay.
The count is an exact, pipeline-disabled search across primary shards. A timed
out or early-terminated response, skipped shard, or approximate total cannot
establish destination emptiness or completeness. The search credential must
see every destination record.
A resumed dry run only reconciles planned IDs (also for complete checkpoints)
and reports `planned_range_reconciled` and `reconciled_present_count`. This
read-only check does not cover unrelated destination IDs. Neither refresh nor
count replaces final verification or the operator's writer fence. The import
refuses unsupported state, including retention holds and delete policies,
evidence, candidates and credentials. If an operator enables
`allow_source_vector_cleanup=True`, eligible pending vector-cleanup jobs are
counted and remain on SQLite; the import does not complete them. It embeds each new
batch before writing and saves it in the private checkpoint. Resume reuses that
batch without re-embedding, and refuses records that differ from the saved digest.
The checkpoint can hold pending fact text and vectors; restrict access to it.
There is no automatic migration, dual-write, or fallback. A SQLite derived
vector index is not an authority corpus and will fail the mapping checks.

If you are evaluating a future cutover:

1. Keep SQLite authoritative and keep its backup/recovery evidence current.
2. Create a **separate** new authority index for the target scope.
3. Re-ingest a reviewed, synthetic or explicitly approved subset with
   `memory_remember`, using stable `request_id` values that you record.
4. Compare record counts, sampled content and positive/negative recall against
   the SQLite source. Expect provenance, history and candidate state to be
   absent; decide whether that loss is acceptable.
5. Exercise restart, embedding outage, index degradation and an isolated
   snapshot restore.
6. Freeze writes, repeat the comparison under change control, and keep the old
   store intact for rollback.

Do not cut over a live Hermes profile or delete the SQLite store while any of
the following remain true: no parity for the operations you depend on, no
automated migration/backfill, no tested restore path for the authority index,
or no rollback plan for writes accepted only in authority mode. Reverting to
SQLite does not merge authority-mode writes back; those records must be
reconciled explicitly.

SQLite import does not admit `operational` records, and the OpenClaw authority
client does not accept explicit writes in that category. A v1 handle (including
an older runtime) rejects the v2 index, including for retention operations.
Switching back to a separate v1 index does not reconcile v2 writes; keep a v2
handle available for reconciliation. Prefetch exclusion does not exempt
operational records from retention.

## Production readiness checklist

- [ ] The index is dedicated, concrete, and named for exactly one
      namespace/workspace; no aliases or wildcards are involved.
- [ ] Initialization was run with a create-capable identity, and the runtime
      identity has no index-create/delete or cluster-admin permission.
- [ ] Remote OpenSearch and embedding endpoints use TLS with a verified trust
      root; the MCP listener is loopback-only.
- [ ] Read and write MCP tokens are distinct, at least 32 printable ASCII
      characters, stored in the secret manager, and bound to the intended
      workspace.
- [ ] The embedding model and dimension match the mapping and are recorded.
- [ ] A fresh process passes health, positive recall and a negative control.
- [ ] A write was confirmed by readback, a correction used the inspected
      revision, and a forget suppressed recall.
- [ ] Shard/replica health is understood and writes are not silently blocked by
      a yellow index.
- [ ] Snapshot backup and an isolated restore have been tested; the tombstone
      and snapshot retention boundary is documented.
- [ ] Capacity, tombstone growth and reindex ownership are assigned.
- [ ] Operators have tested their configured credential rotation and shutdown
      procedure and know how to reconcile a missing write acknowledgment.
- [ ] No dependent workflow requires candidate review, provenance, full SQLite temporal retrieval policies,
      retention, source sync or Hermes background memory.

## Related

### Optional candidate queue

Supply `--authority-candidate-index NAME` with `--storage-backend opensearch`
to register `candidate_capture`, `candidate_inspect`, `candidate_approve`,
`candidate_recover`, and `candidate_reject`. Run the same configuration with
`--initialize-authority` to initialize the two distinct indexes before starting
the service. These tools require the write credential, including inspection.
Approval binds the exact content digest and review receipt. After the candidate's
review CAS, approval creates the ordinary authority record through the same
vector-producing, create-only OpenSearch write/readback path as a direct memory;
normal `memory_search_hybrid` can then retrieve it. Pending and rejected
proposals are never written to the authority index.

This is a cross-document workflow, **not a native atomic transaction**. If the
process fails between candidate review and authority creation, call
`candidate_recover` with the same candidate ID, confirmation digest, and original
review request ID. If the authority write committed but its response was lost,
the deterministic promotion request ID reads back that exact record. A forgotten
record is terminal for that activation: recovery refuses rather than recreating
it. This queue does not ingest Hermes transcripts or implement SQLite's consent
and principal-ownership policies; corrections remain ordinary reviewed-memory
corrections, not a replay of candidate activation.

### Structured BSC recall

A writer can call `memory_bsc_project_source` with the ID of a current,
explicitly structured memory to materialize its BSC projection. Materialization
is optional for `memory_bsc_association_recall` and `memory_bsc_sequence_recall`.
Both readers revalidate the source revision before returning it. On a confirmed
projection miss, they can derive the binding in memory from an already-admitted
current literal. Recall never creates or repairs projections, and malformed or
contradictory readback is not treated as a miss. The separate
`-bsc` index stores derived bindings and digests, not literal role fields.
Its credentials and index settings must allow explicit creation and writes.
Suppression of stale or forgotten sources does not erase derived vectors.
Both recall packets report the literal contract `version` and a
`candidate_limit` of 64 on either backend. OpenSearch can now fill the 32-row
result limit when enough eligible matches are discovered. The shared bounds
do not imply identical candidate discovery or exhaustive results.
The standard Python authority client exposes both readers as
`bsc_association_recall(subject, relation)` and `bsc_sequence_recall(episode)`.
Each confirms the configured scope with the read credential before recall and
returns the full evidence or abstention packet.

### Optional evidence index

Supply `--authority-evidence-index NAME` with `--storage-backend opensearch`
to expose the evidence tools. Initialize that named index with the same flags
and `--initialize-authority` before starting the service. Keep it distinct from
the authority, candidate, and BSC indexes. The read credential can list
metadata bound to current source revisions. Evidence bodies, append,
revalidation, verification, and closure require the write credential.
Evidence bindings include the current source ID, content hash, and revision.
These tools do not add SQLite's retrieval attribution or a signed audit chain.

### Retention

`memory_set_retention` requires the expected current revision and sets expiry
on the native record, including its retained revisions. Once that deadline
passes, earlier revisions are withheld from point and interval recall too.
SQLite suppression instead applies to the specified fact ID; suppressing a
corrected tip does not suppress its separate predecessor ID. This difference
also affects historical evidence references and is a retention parity gap.
Do not weaken native expiry or translate SQLite suppression as a record-wide
deadline during migration. Use `memory_retention_preview`
to obtain a bounded candidate set and its digest. Native discovery accepts a
window of at most 200 candidates and checks the exact deadline on realtime
readback before applying the 100-record batch limit. A later deadline in the same indexed
millisecond does not consume a slot. Discovery overflow still refuses rather
than producing a partial preview. `memory_retention_execute`
requires the same preview timestamp, policy version, digest, an explicit
`confirmed: true`, and a request ID. The digest binds the concrete cluster and
index UUIDs, so a restored or replaced authority needs a fresh preview even if
the records and their versions match. Unapplied previews from earlier builds
also need to be regenerated; existing execution receipt lookup is unchanged.
The write credential is required to set
expiry or execute. If a retry reports `partial`, inspect the result and preview
the remainder under a new request ID. Retry and read-only receipt lookup use
the same metadata-only verification. If a receipt candidate disagrees with
its realtime version, retry fails rather than reporting `applied`, reporting
`partial`, or planning more writes. Tombstones remove the current payload;
they do not erase older segments, snapshots, or backups.

To inspect an OpenSearch execution receipt without writing, use the loopback
MCP endpoint and set `PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN` in the
environment to the dedicated reader for the requested scope:

```sh
palimpsest-cli --namespace "$NAMESPACE" --workspace "$WORKSPACE" \
  retention-receipt --authority-endpoint http://127.0.0.1:15301/mcp \
  --request-id "$REQUEST_ID"
```

Use the exact request ID. `applied` means all expected tombstones were observed;
`partial` means only some were observed. `not_found` means no receipt was visible,
including after an execution that affected zero records. None of these statuses
proves batch atomicity or authorizes a retry. The command never writes to
OpenSearch or falls back to SQLite. Omitting `--authority-endpoint` keeps the
existing local SQLite command.

- [Authority core fixture tests](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/tests/test_opensearch_authority.py) and [authenticated MCP fixture tests](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/tests/test_opensearch_authority_mcp.py) exercise revision conflicts, stale-hit suppression and SQLite-free dispatch. They do not certify live OpenSearch compatibility, restore or ranking quality.
- [Storage backends and derived projections](backends.md)
- [Deployment](deployment.md)
- [Security and privacy](security.md)
- [Recovery requirements](recovery.md)
- [Operations](operations.md)
- [Attach an MCP client](getting-started.md#route-b-attach-hermes-to-an-existing-service)