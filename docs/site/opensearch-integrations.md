# Optional integrations and extensions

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
