# Weaviate native vector backend

`palimpsest.weaviate_vector_backend.WeaviateVectorBackend` speaks Weaviate's
REST `/v1/objects` and `/v1/graphql` protocols directly, without a gateway or
additional Python dependencies. This is a candidate-only derived index. SQLite
remains authoritative for facts, scope, provenance, revisions and tombstones.
This is not an MCP HTTP `--storage-backend` choice. A vector match cannot
authorize a fact or bypass Store validation. See the pinned
[native source](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/palimpsest/weaviate_vector_backend.py).

## Explicit lifecycle

The native factory and explicit engine selector support `weaviate`. Constructing or closing an instance performs no network I/O.

```python
from palimpsest.weaviate_vector_backend import WeaviateVectorBackend

backend = WeaviateVectorBackend("http://127.0.0.1:8080",
                                class_name="PalimpsestVector", dimension=2)
# For an existing collection, read schema without changing data:
status = backend.inspect()
# Only when explicitly authorized to create a missing collection:
backend.initialize()
backend.upsert("example-key", [1.0, 0.0], {"dimension": 2})
vector, metadata = backend.get("example-key")
candidates = backend.search([1.0, 0.0], limit=10)
backend.delete("example-key")
backend.close()
```

The supported class must use unnamed, user-provided vectors (`vectorizer: none`)
and cosine distance. Run `initialize()` or require `inspect()['ready']` before
using an existing class. Search does not silently fetch, initialize or repair
schema, and assumes that this explicit schema admission remains valid. Do not
change the class's distance metric out of band. Named vectors and multi-tenancy
are not supported by this slice. Readiness checks schema compatibility only;
it is not data parity, model compatibility, authorization or migration proof.
Initialization creates a missing schema, verifies it, and refuses an incompatible
existing schema without updating it. No method backfills or migrates data.

## Object and query contract

Keys map deterministically to UUIDv5 using a fixed module namespace and the
class name plus a NUL separator plus the original key. The original key is kept
in the `palimpsest_key` text property; metadata is JSON in the
`palimpsest_metadata` text property, preserving nested metadata without relying
on automatic property-schema creation. Treat the class as dedicated to this
adapter. Changing the class name changes the UUID mapping.

Upsert checks the class-bound object path first, creates with POST `/v1/objects`
when absent, and replaces with PUT `/v1/objects/{class}/{uuid}` when present.
It validates the stored class, UUID and original key before replacing an object.
Concurrent create/delete races surface as failures; there is no blind overwrite
retry or transactional guarantee across the existence check and write.
Get and delete always use class-bound paths. Missing get returns `None`;
missing delete is idempotent. Get returns `(normalized_vector, metadata)`.

Writes, reads and search result vectors use shared `vector_identity` validation,
including dimension and versioned identity checks. Legacy metadata is not
implicitly upgraded. GraphQL Get uses `nearVector`, requests IDs, vectors and
cosine distances via `_additional`, and converts distance to shared cosine
similarity as `1 - distance` (same: 1, orthogonal: 0, opposite: -1). Search rejects
duplicate keys, wrong UUIDs, incompatible vectors, non-finite/out-of-range scores
and over-limit responses. Limit must be an integer, at most 1000; nonpositive
limits return no results without network I/O. Candidate metadata is not trusted
as current source state.

## Transport and authentication

An optional `api_key` supplies an Authorization Bearer header. Keep credentials
in server-side configuration, not URLs, source files or diagnostic output.
Non-loopback endpoints require explicit `allow_remote=True`; use HTTPS outside
trusted local transport. The shared vector transport disables redirects and
ambient proxies. Successful response reads are bounded to 8 MiB plus one
oversize-detection byte. HTTP error bodies are not read and are closed.
Transport failures and malformed responses use fixed diagnostics, not vendor
messages or rejected values. Authentication failures do not fall back to
anonymous requests. There is no implicit retry.

## Verification and limits

`tests/test_weaviate_native_backend.py` uses a real loopback HTTP fixture for
native request shapes, create/update/get/delete, bearer attachment, schema
inspection/creation, validation, score conversion and failure sanitization.
A bounded-read probe also checks read size and response closure.

These are protocol fixture tests for code present in this tree, not a claim of a
verified live Weaviate installation, enablement or cross-version certification.
The adapter does not implement SDK support, distributed transactions,
retention identity, physical erasure or deletion certificates. A successful
class-bound delete is not proof that historical destinations, backups or other
derived copies were erased. Factory selection is tested through ResearchLayer; live deployment and migration require their own gates.

See [vendor safeguards](vendor-safeguards.md#weaviate) for response verification
and why a replacement is not compare-and-swap.

Protocol references:

- [Official REST API reference](https://docs.weaviate.io/weaviate/api/rest)
- [Official OpenAPI specification](https://github.com/weaviate/weaviate/blob/main/openapi-specs/schema.json)
- [Vector search](https://docs.weaviate.io/weaviate/search/similarity)
- [Distance metrics](https://docs.weaviate.io/weaviate/config-refs/distances)

## Engine configuration

Set `PALIMPSEST_NATIVE_VECTOR_BACKEND=weaviate`, URL, DIMENSION and INDEX (the INDEX names the class, e.g. `PalimpsestVector`) with the shared native prefix. Bearer API key, timeout and explicit remote opt-in are supported. Only unnamed `vector` fields and bearer/none authentication are supported; conflicting auth refuses. The engine selector pins dimensions without network I/O. Index schema is still initialized only by an explicit operator call; selection never starts a service or backfills data.

The embedding provider is configured separately. SQLite hybrid reranking looks
up vectors for already eligible SQLite records rather than trusting standalone
`nearVector` results. See [retrieval boundaries](backends.md#retrieval-is-not-interchangeable)
and [backend switching](backend-switching.md).
