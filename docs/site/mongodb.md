# MongoDB derived vector backend

`palimpsest.mongo_vector_backend.MongoVectorStore` provides native PyMongo
Collection CRUD and bounded Atlas `$vectorSearch` queries. SQLite remains the
memory authority: it owns recovery, evidence, revisions and forget decisions.
MongoDB is a selectable **projection**, not an MCP HTTP `--storage-backend`
choice. The [native adapter is implemented in this source tree](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/palimpsest/mongo_vector_backend.py);
record authority and live-service certification are not part of that support.

## Explicit configuration

Install the optional official driver with `pip install ".[mongodb]"` from a checkout for the URI route.

```python
from palimpsest.mongo_vector_backend import MongoVectorStore

# A caller-owned, preconfigured PyMongo Collection; no driver import is needed
# for injected offline Collection contracts.
backend = MongoVectorStore(dimension=1536, collection=collection,
                           index="palimpsest_vector", timeout=10)
```

Alternatively pass `uri`, `database`, and `collection_name` instead of
`collection`. Resolve the URI from private server configuration; never print it.
Construction performs no network access, imports no driver, creates no client,
and creates no collection/index. The URI client is created lazily with
`connect=False` and finite server selection, connect, socket and operation
timeouts. Caller-injected Collections retain their own client timeout settings;
the constructor cannot override these. Query aggregation additionally uses
`maxTimeMS`. Driver exceptions are replaced with fixed diagnostics without
exception chaining; diagnostics contain no connection URLs or credentials.
The module does not start sessions or implement wire authentication itself.

## Setup and read-only inspection

An operator must explicitly provision a collection and a vector search index
named `palimpsest_vector` with this definition (replace 1536 with the configured
dimension):

```json
{"fields": [{"type": "vector", "path": "vector", "numDimensions": 1536, "similarity": "cosine"}]}
```

Use the official MongoDB administration interface or PyMongo SearchIndexModel
and `create_search_index` outside this backend. Index creation is asynchronous;
wait for its status to become READY and queryable. `backend.inspect()` only
calls `list_search_indexes(name=...)`, verifies the exact definition and status,
and returns fixed readiness reasons. It does not initialize anything. Missing
permissions, unsupported inspection, and connection failures return
`backend_unavailable`. Compatible definitions with additional filter fields are
conservatively reported as mismatches in this bounded slice. Readiness is not
data parity, migration completion, or retention proof.

## Contract and limits

`upsert(key, vector, metadata=None)` replaces by string `_id` with upsert enabled;
`get(key)` returns `(vector_list, metadata)` or None; `delete(key)` is idempotent.
Writes require acknowledged results. CRUD may create a missing collection under
normal MongoDB upsert semantics: provision it explicitly before use if this is
undesired. There is no implicit index initialization or backfill.

Vectors are validated and normalized with shared `vector_identity` helpers.
Versioned metadata must include valid model, dimension, scope, content hash,
normalization and generation policy. Reads validate the same fields and reject
non-unit versioned records rather than silently repairing them. Legacy metadata
is not upgraded. Expected current content/scope/model identity and tombstones
must still be checked against SQLite by the engine; this adapter cannot infer
current authoritative content from a hash alone.

The adapter's `search(vector, limit=10)` runs native `$vectorSearch` as the first pipeline
stage, with at most 1000 results, at most 10000 candidates, a server-side limit,
and bounded cursor consumption. Nonpositive integer limits return no results.
Atlas normalized cosine scores are mapped from [0, 1] to shared cosine [-1, 1];
invalid scores, duplicate IDs, malformed identities and oversized result counts
are rejected. This is approximate candidate retrieval, not an authorization
filter. The returned metadata and records require authoritative admission.
PyMongo decodes BSON batches before the adapter can apply its
[record-size safeguard](vendor-safeguards.md#mongodb); the check is not a
pre-allocation limit on BSON decoding. `close()` closes only a client owned by
the URI route, never an injected Collection's client.

## Verification and boundaries

Offline contract tests use a faithful session-free Collection fake covering
CRUD replacement/readback, pipeline shape and score conversion, shared identity
validation, read-only inspection, and optional driver/configuration/error
boundaries. No live MongoDB/Atlas service or actual driver network/authentication
was verified. Availability of `$vectorSearch` and search-index administration
must be checked for the actual deployment; ordinary MongoDB CRUD support alone
does not establish vector-search availability. No claim is made for unsupported
vendor products or versions. There are no production operations in this slice.
A delete acknowledgement is not a deletion certificate for backups, exports,
replicas, or historical destinations. No migration or deletion proof is issued.

## Engine selection and network policy

Set the common native selector URL, index, dimension and timeout plus `PALIMPSEST_NATIVE_VECTOR_DATABASE` and `PALIMPSEST_NATIVE_VECTOR_COLLECTION`. The URL is a private MongoDB connection URI, not an HTTP endpoint. Keep credentials in the server secret manager; generic REST bearer/basic variables refuse for this backend. Set `PALIMPSEST_NATIVE_VECTOR_ALLOW_REMOTE=true` explicitly for non-loopback seeds or SRV URIs. Default loopback mode uses `directConnection=True` to prevent replica discovery from widening network access; remote opt-in permits normal driver topology discovery. The constructor validates seed hosts and ports without DNS or network I/O. Enrichment attachment still requires the configured embedding provider; deterministic SQLite retrieval remains available without enrichment.

Set `PALIMPSEST_NATIVE_VECTOR_BACKEND=mongodb` to opt in. SQLite hybrid
reranking uses eligible record IDs; the adapter's standalone ANN query is not an
alternative authorization path. See [storage and retrieval roles](backends.md#retrieval-is-not-interchangeable)
and [restart-scoped switching](backend-switching.md).
