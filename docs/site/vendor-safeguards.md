# Native vendor safeguards

MongoDB and Weaviate remain derived indexes; SQLite remains authoritative. These checks are tested with official-driver fakes and loopback REST fixtures, not live vendor installations.

## MongoDB

Writes reject records whose compact UTF-8 JSON representation exceeds 16 MiB before calling the driver. This JSON work limit is not an exact BSON size estimate: the official driver and server may impose additional encoding and document-size restrictions. Metadata must be recursively JSON-compatible, including string object keys, finite numbers, lists and no opaque Python objects. Reads and search results apply the same JSON representation limit after the driver has returned; this is not a pre-allocation bound on driver decoding. Search results are ordered by descending shared cosine score and then key.

## Weaviate

Write responses must match the requested metadata and normalized vector, not merely contain the expected object UUID. Before a replacement, the existing model, dimension, namespace, workspace and generation policy must match; content hashes and source revisions may advance within that space. A mismatch refuses the overwrite. This GET-before-PUT check is not a server-side compare-and-swap and cannot eliminate external write races.

Schema inspection refuses duplicate property names instead of accepting the final duplicate. Success statuses are method-specific: GET and PUT require 200, POST permits 200/201, and DELETE requires 204. An unexpected success status is an uncertain operation outcome, not permission to replay a mutation.

These safeguards do not create indexes automatically, copy data on backend selection or certify deletion from historical destinations. Vendor activation and real-service acceptance are separate operator gates.
