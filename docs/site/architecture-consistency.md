# Consistency and failure guarantees

Decide when to stop, reconcile or rebuild after a remote write.

## Design constraints worth remembering { #design-constraints-worth-remembering }

- SQLite must live on **local storage**, not NFS.
- Remote identity is credential-derived; a request cannot choose another principal.
- A search/vector projection is replaceable. It is not the record authority.
- Retrieved text is untrusted data, not an instruction to run tools or change policy.
- A correct retrieval does not establish an improved agent outcome.


## OpenSearch vector projection lifecycle { #opensearch-vector-projection-lifecycle }

The native OpenSearch backend can now participate in tracked materialization and
cleanup. Destination identity binds the endpoint, concrete index UUID, cluster
UUID, field and dimension. Alias destinations, replaced indexes, incompatible
mappings and unrecognized backend implementations fail closed. Configure trusted
TLS with `PALIMPSEST_NATIVE_VECTOR_CA_FILE` and a dedicated scoped basic-auth
credential; selection never creates an index or backfills memories automatically.

Materialization records durable intent before remote writes and requires all-shard
acknowledgement and exact readback. Uncertain writes remain held for operator
reconciliation, including across restart; they are not automatically replayed.
Cleanup verifies deletion/readback against the same destination and generation.
Existing unknown historical obligations are not erased by backend selection.

OpenSearch has no document-write condition on an index UUID: before/after UUID
checks are observational, not a distributed transaction. Operators must exclude
concurrent index/alias administration and unmanaged writes. Logical deletion from
the active index does not prove erasure from snapshots or physical media.

A live OpenSearch 3.9.0 synthetic acceptance exercised materialize → vector-rerank →
repeat/no-write → forget → cleanup/readback. The actual vendor includes an empty
HNSW `parameters` map on readback; only that equivalent empty default is normalized,
not arbitrary field/method changes. SQLite remains authoritative for all evidence,
permissions, provenance and lifecycle admission.

OpenSearch 3.x derived vector source reconstructs lossy vector values by default.
New lifecycle indexes explicitly disable `index.knn.derived_source.enabled`; exact
persisted source readback remains mandatory, without approximate tolerance.
Existing reconstructed-source indexes must use an explicitly provisioned new
destination; do not erase unknown obligations or retry uncertain writes.

This guarded projection is not the OpenSearch-only [authority mode](architecture-storage-authorities.md). It
remains a derived index; SQLite still owns every fact and lifecycle decision.

[← Architecture](architecture.md)
