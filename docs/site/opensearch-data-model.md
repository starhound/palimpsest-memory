# Data model and tool lifecycle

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
