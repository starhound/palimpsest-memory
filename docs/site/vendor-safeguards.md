# Native vendor safeguards

These are safeguards for [derived vector adapters](backends.md), not the
authority transaction or a vendor data-erasure guarantee. SQLite still decides
which sources and revisions may be recalled. The pinned
[vendor safeguard tests](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/tests/test_native_vendor_safeguards.py)
use PyMongo-compatible fakes and loopback REST fixtures, not live services.

## MongoDB

Writes reject records whose compact UTF-8 JSON representation exceeds 16 MiB before calling the driver. This JSON work limit is not an exact BSON size estimate: the official driver and server may impose additional encoding and document-size restrictions. Metadata must be recursively JSON-compatible, including string object keys, finite numbers, lists and no opaque Python objects. Reads and search results apply the same JSON representation limit after the driver has returned; this is not a pre-allocation bound on driver decoding. Search results are ordered by descending shared cosine score and then key.

## Weaviate

Write responses must match the requested metadata and normalized vector, not merely contain the expected object UUID. Before a replacement, the existing model, dimension, namespace, workspace and generation policy must match; content hashes and source revisions may advance within that space. A mismatch refuses the overwrite. This GET-before-PUT check is not a server-side compare-and-swap and cannot eliminate external write races.

Schema inspection refuses duplicate property names instead of accepting the final duplicate. Success statuses are method-specific: GET and PUT require 200, POST permits 200/201, and DELETE requires 204. An unexpected success status is an uncertain operation outcome, not permission to replay a mutation.

## Elasticsearch and OpenSearch

The native REST vector clients bind document reads and acknowledgements to
the requested index and document ID and refuse timed-out or failed-shard search
results. Their [readiness checks](backends.md#read-only-readiness-inspection) do
not prove data parity or deletion. Only the exact native OpenSearch adapter
has the [tracked cleanup path](backend-switching.md#cleanup-limits), limited to
the verified active index. This is unrelated to [OpenSearch authority writes](opensearch-memory-authority.md#tool-and-lifecycle-reference).

No safeguard here creates an index on selection, copies data implicitly or
certifies deletion from historical destinations. A timeout can leave an
unconfirmed write; inspect the intended destination before considering a retry.
