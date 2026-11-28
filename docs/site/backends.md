# Storage authority and vector backends

Choose **one authoritative store per deployment**. The authority is where a
record is committed, corrected, forgotten and recovered. A vector projection
accelerates or reranks retrieval; it does not own the record, authorize recall,
or repair provenance. In particular, **OpenSearch has two different roles**
with different configuration and index schemas.

| Choice | Role in this source tree | Evidence and limits |
| --- | --- | --- |
| SQLite (`--storage-backend sqlite`, default for MCP HTTP) | Local transactional record authority; owns facts, evidence, review, revisions and lifecycle | Default engine path and [SQLite recovery tooling](recovery.md); use a local filesystem, not a shared network mount |
| OpenSearch (`--storage-backend opensearch`, MCP HTTP only) | Experimental record authority; text and embedding commit together in one scoped document | [Native CRUD and hybrid recall](opensearch-memory-authority.md); reduced tool surface, no SQLite fallback, index snapshots are operator-managed |
| Default local SQLite vector store or explicit `sqlite3` selector | Optional derived enrichment, not the authoritative SQLite database | Local storage and validation tests; the explicit wrapper does not supply the default store's retention identity |
| Native `opensearch` vector selector | Derived OpenSearch REST adapter | Fixture-tested protocol and a narrowly scoped, identity-checked active-index cleanup path; never snapshot erasure proof |
| Native `elasticsearch` vector selector | Derived Elasticsearch REST adapter | Fixture-tested protocol; no record-authority mode or certified destination cleanup |
| Native `mongodb` or `weaviate` vector selector | [MongoDB](mongodb.md) driver or [Weaviate](weaviate.md) REST/GraphQL projection | Implemented in this tree; driver fakes or HTTP fixtures, not live-vendor validation or record authority |

Only `palimpsest-mcp-http` offers this storage selector. In its SQLite branch
`--db` supplies the local database path; the local data CLI (`python -m
palimpsest.cli`), Python Store, JSON HTTP service and MCP stdio also use the
SQLite engine. The OpenSearch branch rejects an explicit `--db` and a separate
vector selector. There is no built-in dual-write or automatic switch between
authorities. See the [MCP HTTP CLI and startup branch at this revision](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/adapters/palimpsest_mcp_http.py#L313-L403).

### Retrieval is not interchangeable

SQLite plain `search` and `search_page` are lexical. Its default `search_hybrid`
uses eligible SQLite candidates and adds deterministic BSC and entity signals.
Optional embedding reranking looks up vectors by those eligible record IDs;
it does not send a corpus-wide vendor k-NN query as a substitute for SQLite
admission. If enrichment cannot be used, the SQLite hybrid path retains
deterministic retrieval. OpenSearch authority instead queries its own lexical,
k-NN and entity channels, rereads current documents and adds BSC to the fused
ranking. An embedding outage fails that hybrid search; it does not fall back
to lexical-only results or SQLite. Shared signal names do not establish equal
ranking, filtering, provenance, pagination or client compatibility. See
[retrieval](retrieval.md) and the [SQLite research routing and vector checks](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/palimpsest/research.py#L531-L656).

## Elasticsearch and OpenSearch

`palimpsest.native_search_backends.create_native_vector_backend` explicitly selects native REST clients for Elasticsearch 8.x and OpenSearch 2.x. Constructors perform no I/O. Call `initialize()` explicitly to create a missing cosine-vector index or validate an existing mapping. Incompatible mappings refuse; existing indexes are never rewritten.

```python
from palimpsest.native_search_backends import create_native_vector_backend
backend = create_native_vector_backend(
    'elasticsearch', 'http://127.0.0.1:9200', 'agent-vectors', 2)
backend.initialize()
backend.upsert('example', [1.0, 0.0], {'source': 'disposable-example'})
vector, metadata = backend.get('example')
matches = backend.search([1.0, 0.0], limit=5)
backend.delete('example')
backend.close()
```

Use `opensearch` for the OpenSearch dialect. Configuration pins vector dimensions and optional vector field. Endpoint access is loopback-only unless `allow_remote=True` is explicit. HTTP redirects and ambient proxies are disabled. Use `auth_mode='bearer'`, `auth_mode='api_key'` for an already encoded Elasticsearch API key, `auth_mode='basic'` with separately supplied `username`/`password`, or `auth_mode='none'`. An omitted mode selects bearer if a key is supplied and none otherwise. Explicit bearer and API-key modes require a key. Conflicting combinations and header controls refuse before I/O. AWS SigV4 is not implemented. Prefer TLS outside disposable loopback tests.

## Explicit environment selection

`PALIMPSEST_NATIVE_VECTOR_BACKEND` is the engine's explicit opt-in selector. `palimpsest.native_search_backends.native_vector_backend_from_environment` builds the backend from:

- `PALIMPSEST_NATIVE_VECTOR_BACKEND`: `sqlite3`, `elasticsearch`, `opensearch`, `mongodb`, or `weaviate`
- `PALIMPSEST_NATIVE_VECTOR_URL`: endpoint, loopback-only unless `PALIMPSEST_NATIVE_VECTOR_ALLOW_REMOTE` is explicitly `1`/`true`/`yes`
- `PALIMPSEST_NATIVE_VECTOR_INDEX`: index name
- `PALIMPSEST_NATIVE_VECTOR_DIMENSION`: pinned vector dimension
- `PALIMPSEST_NATIVE_VECTOR_API_KEY`: key for bearer or API-key auth where supported
- `PALIMPSEST_NATIVE_VECTOR_TIMEOUT`: optional per-request timeout
- `PALIMPSEST_NATIVE_VECTOR_FIELD`: optional document vector field

Use `PATH` and `DIMENSION` only (besides `BACKEND`) for explicit `sqlite3`.
MongoDB also needs `DATABASE` and `COLLECTION`; Weaviate uses `INDEX` for its
class name. See the [selector implementation](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/palimpsest/native_search_backends.py#L563-L693).

An absent selector leaves the default unchanged: when embedding enrichment is
enabled and configured, the local derived store uses `PALIMPSEST_VECTOR_DB`
or `<memory database>.vectors.sqlite3`. `REMOTE_GPU_EMBEDDING_URL` configures an
embedding service; `PALIMPSEST_EMBEDDING_ENABLED=0` disables this SQLite
enrichment path. Invalid explicit selector configuration refuses at construction,
even if enrichment is disabled. Selection performs no network request, creates
no native index, and does not copy vectors. Provision the destination explicitly.

Document CRUD uses the vendor REST paths, not a private gateway. Search returns cosine-scale scores from the supported cosine mappings. `get()` returns `(vector, metadata)` to match the local vector-store interface. Reads revalidate shape and dimension. Versioned metadata validates model, hash, scope, and generation identity through the shared vector policy.

## Verification and integration boundary

Native clients speak vendor protocols. The generic HTTP gateway clients in
`palimpsest.vector_adapters` implement a different contract and are not returned
by the native factory. Ordinary vector-write acknowledgement is not necessarily
immediate search visibility. Neither adapter availability nor fixture coverage
certifies a live cluster, driver authentication, migration, or retrieval quality.

Only the exact default `SQLiteVectorStore` and the exact native OpenSearch
adapter participate in the SQLite Store's [tracked cleanup protocol](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/palimpsest/vector_lifecycle.py#L1-L12).
For OpenSearch that means a verified concrete destination, tracked write
generation, shard acknowledgement and absence readback. Changed or unknown
destinations and uncertain writes keep obligations pending. This never proves
absence from snapshots, backups or historical destinations.

## Read-only readiness inspection

Call `backend.inspect()` before a planned backend change. It reports `ready`, a fixed `reason`, backend type and dimension without exposing endpoint or credentials. Inspection sends a GET only; it never initializes or rewrites an index. Missing and incompatible indexes stay unready. Readiness is not data parity, migration completion or deletion proof.

## Release scope

This page describes the pinned public source, not an assertion that a package,
image or running service includes or enables these paths. Verify the installed
artifact and its CLI. The native vector adapters, finite projection tool and
experimental MCP authority are implemented here. Automatic cross-authority
migration, full OpenSearch feature parity and additional record authorities
are not provided.

## Result integrity and bounds

Native reads and document acknowledgements bind the requested document ID and configured index. Search validates returned vector identity, refuses cross-index hits, timeouts and failed-shard partial results, and never treats them as complete success. OpenSearch readiness also requires enabled kNN settings. Outgoing serialized JSON is capped at 8 MiB before transmission; incoming reads have a separate 8 MiB allocation cap plus one detection byte. The outgoing cap does not promise streaming serialization.

## Projection operations { #version-090-candidate }

See [backend switching](backend-switching.md) for read-only checks and the
[explicit projection tool](backend-projection.md) for a finite known-key copy.
Neither command transfers record authority.

### Reviewed workflow-label expansion

[Reviewed lexical alias packs](lexical-alias-packs.md) are SQLite retrieval
policies, not vector-adapter settings or OpenSearch authority features.

### Native protocol regression isolation

Native backend protocol tests use per-test loopback nodes and drain admitted
request handlers during cleanup. A client timeout does not cancel a write already
admitted by a backend; diagnose an uncertain mutation before taking further action.

### Administrator TLS certificate inspection

`native_tls_inspect` (MCP tool `memory_native_tls_inspect`) performs one bounded,
read-only TLS handshake for the explicitly configured native Elasticsearch or
OpenSearch endpoint. It requires an authenticated administrator principal. The
response contains only a configured endpoint alias (default `native-vector`),
backend type, `verification_result`, `verified`, `valid_from`, `valid_until`,
`days_until_expiry` and a bounded `probe_timeout_seconds`. Validity fields are
populated only after successful verification. Set
`PALIMPSEST_NATIVE_VECTOR_ALIAS` to a stable operator-chosen label; labels are
limited to letters, digits, dot, underscore and dash. URLs, hostnames, paths,
certificate names, serials and credentials are never returned.

The probe uses the configured CA file when present and otherwise the platform
trust store. Hostname and chain checks remain enabled. Resolution, connection,
and TLS handshake share one five-second maximum budget in an isolated child
process; a blocked resolver or handshake is terminated and reaped when that
budget expires. Process startup/teardown scheduling is outside that probe
budget. The child inherits only bounded platform trust-store overrides; on
Linux its library search directory is derived from the running interpreter's
base installation (`<base_prefix>/lib`) so shared Python builds can start.
Ambient loader paths, preload hooks, Python paths, application credentials and
TLS key-log settings are not inherited. `verification_result`
distinguishes `verified`, `hostname_mismatch`, `expired_certificate`,
`not_yet_valid`, `untrusted_certificate`, `certificate_verification_failed`,
`timeout`, `unreachable`, `trust_configuration_error` and
`tls_not_configured` outcomes;
failed verification does not expose dates from an unverified peer certificate.
HTTP endpoints return `tls_not_configured` without a network request. This is a
point-in-time observation and does not alter backend selection or readiness.

### Bounded OpenSearch drift audit

For an existing local authority database and explicitly configured native
OpenSearch backend, run:

```bash
python -m palimpsest.cli --db /path/to/existing/memory.sqlite3 \
  --namespace example --workspace project \
  opensearch-drift-audit --sample-limit 50 --trusted-local-admin-consent
```

This on-demand local-administrator command opens SQLite read-only without
initializing schema. It compares a deterministic scoped sample of active
materialization receipts with exact OpenSearch documents, source fingerprints,
configured embedding-model identity, and cluster/index/schema identity before
and after the sample. At most `sample_limit + 4` backend requests are issued;
all are GETs. No embedding provider is constructed or called. Missing model
configuration, unavailable targets, replaced indexes, aliases, incomplete shard
accounting and uncertain write receipts remain `unknown`, not healthy. Missing
or incompatible documents report drift. A healthy sampled record is not proof
of unsampled parity, concurrent-write exclusion, recovery or deletion.

The supported range is 1–200 receipt rows. The report never initializes an
index, repairs, backfills, deletes or updates receipts. This slice is verified
with disposable protocol fixtures, including the CLI path; it does not certify
live-vendor execution or production activation. The command is a trusted-local
operator path, not a new HTTP/MCP operation. Ordinary `inspect`,
`provenance-inspect` and `correction_history` keep their independent read-only,
existing-database-only behavior.

### Content-free cleanup backlog inspection

For an existing local authority database:

```bash
python -m palimpsest.cli --db /path/to/existing/memory.sqlite3 \
  --namespace example --workspace project lifecycle-integrity
```

The existing `lifecycle_integrity` HTTP operation and MCP tool
`memory_lifecycle_integrity` expose the same `cleanup_backlog` object. Counts
include only jobs anchored to memories authorized for that principal in the
Store's exact namespace/workspace. Fixed pending-age buckets are `under_1h`,
`1h_to_24h`, `1d_to_7d`, `over_7d` and `unknown`; malformed or future timestamps
are unknown. State counts, due/not-due, unknown-destination, prior-failure and
potentially uncertain OpenSearch-outcome counts contain no payloads, provider
errors or destination identifiers. This diagnostic scans local authorized
inventory; fixed buckets do not promise bounded total query work.

Uncertainty is inferred from durable in-flight write or failed remote-attempt
markers, not proof that a vendor mutation succeeded. Inspection performs no
backend I/O, retry, repair, initialization or obligation clearing, including
when a backend is unavailable or replaced. It does not establish erasure,
external-store availability or historical destination absence. Disposable
protocol/HTTP/stdio-MCP/CLI tests cover these contracts; production activation
and live-vendor acceptance remain separate release gates.
