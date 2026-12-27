# Operations, recovery, and troubleshooting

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
