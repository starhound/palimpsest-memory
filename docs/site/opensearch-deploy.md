# Initialize, run, and verify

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
