# SQLite current-record export to OpenSearch

`palimpsest.sqlite_opensearch_migration` is an explicit operator-run export,
not part of startup and not a SQLite-to-OpenSearch authority cutover. It
exports only `memories` rows in the selected namespace/workspace that are
active, uncorrected facts with no parent, supersession, expiration, or
preference state. The source must have the recognized schema labels and exact
current-record column layout. Rows in legacy history/provenance, candidate,
audit, retention, correction, forgetting, promotion, or turn tables cause a
refusal when those tables contain data. The utility does not ingest those
records, SQLite vectors, or audit lineage, and its successful report must not
be described as full database fidelity or authority parity.

The destination is a dedicated export index, never the OpenSearch authority
index. Pre-create it using `OpenSearchExportTarget.mapping_body(namespace,
workspace)` and set zero replicas for a single-node test target. The target
adapter accepts only loopback HTTP, checks the exact cluster name, OpenSearch
distribution, index UUID, scope metadata, strict mapping, and zero replicas.
It does not create or alter an index. The adapter uses Python's standard
library; OpenSearch authority mode has no SQLite/third-party-client runtime
dependency.

```python
from palimpsest.sqlite_opensearch_migration import (
    OpenSearchExportTarget, migrate_current_records,
)

target = OpenSearchExportTarget(
    "http://127.0.0.1:19273", "migration-export-example",
    expected_cluster_name="palimpsest-authority-contract-test",
)
args = dict(source_path="/path/to/store.sqlite3", target=target,
            namespace="operator-scope", workspace="operator-workspace",
            checkpoint_path="/secure/path/migration-checkpoint.json", batch_size=100)
print(migrate_current_records(**args, dry_run=True))  # no target writes/checkpoint
print(migrate_current_records(**args))
```

The source is opened with SQLite `mode=ro`, `query_only`, and one read
transaction. Source rows are hashed and sorted before any writes. Destination
IDs are deterministic SHA-256 IDs bound to database identity and scope. Each
batch is checkpointed atomically only after create/readback equality; reruns
recheck records and safely accept exact existing documents. The final remote
count must equal the source-scope count. Changed source, scope, destination UUID,
malformed checkpoint, or readback mismatch refuses.
Keep the checkpoint protected and retain the source backup; this procedure
never deletes or mutates source data or existing destination documents.
