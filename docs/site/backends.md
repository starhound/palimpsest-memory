# Native search/vector adapters

In SQLite storage mode these adapters are derived projections; their scores
cannot authorize a memory, repair provenance, or override scope and lifecycle
checks. The separate [OpenSearch memory authority](opensearch-memory-authority.md)
mode uses a dedicated index and no SQLite store.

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

- `PALIMPSEST_NATIVE_VECTOR_BACKEND`: `elasticsearch`, `opensearch`, `mongodb`, or `weaviate`
- `PALIMPSEST_NATIVE_VECTOR_URL`: endpoint, loopback-only unless `PALIMPSEST_NATIVE_VECTOR_ALLOW_REMOTE` is explicitly `1`/`true`/`yes`
- `PALIMPSEST_NATIVE_VECTOR_INDEX`: index name
- `PALIMPSEST_NATIVE_VECTOR_DIMENSION`: pinned vector dimension
- `PALIMPSEST_NATIVE_VECTOR_API_KEY`: optional bearer key
- `PALIMPSEST_NATIVE_VECTOR_TIMEOUT`: optional per-request timeout
- `PALIMPSEST_NATIVE_VECTOR_FIELD`: optional document vector field

An absent selector returns `None` and changes nothing. Incomplete or invalid explicit configuration raises `ValueError` (variable names only, never values) instead of being silently ignored, and the research layer rejects the same bad configuration during engine construction. Selection performs no request and never creates an index; `initialize()` stays an explicit operator call.

When the remote-GPU embedding provider is configured (`REMOTE_GPU_EMBEDDING_URL`), the selected backend becomes the derived enrichment vector store; the SQLite store stays the memory authority, and provider failure still falls back to deterministic retrieval. Forget cleanup treats the remote destination identity as unknown, so deletion acknowledgement remains non-authoritative.

Document CRUD uses the vendor REST paths, not a private gateway. Search returns cosine-scale scores from the supported cosine mappings. `get()` returns `(vector, metadata)` to match the local vector-store interface. Reads revalidate shape and dimension. Versioned metadata validates model, hash, scope, and generation identity through the shared vector policy.

## Verification and integration boundary

Loopback fixture protocol tests cover the implementation, environment selection and its failure boundaries, and existing gateway compatibility. **No real Elasticsearch/OpenSearch deployment has yet been verified.** The native factory is explicitly callable by applications, and explicit `PALIMPSEST_NATIVE_VECTOR_*` environment selection is wired into research-layer construction, where invalid configuration is rejected. Generic gateway configuration remains separate. Index refresh/visibility follows backend behavior; document-write acknowledgement is not immediate search visibility.

The [MongoDB native adapter](mongodb.md) supports explicit engine selection with an optional official driver. The [Weaviate native adapter](weaviate.md) supports class-bound REST objects, cosine nearVector queries and explicit engine selection. Remote deletion acknowledgement is not authoritative retention proof, and no remote destination identity certification is provided. Production data/configuration is unchanged. This module is not a replacement authoritative NoSQL database.

## Read-only readiness inspection

Call `backend.inspect()` before a planned backend change. It reports `ready`, a fixed `reason`, backend type and dimension without exposing endpoint or credentials. Inspection sends a GET only; it never initializes or rewrites an index. Missing and incompatible indexes stay unready. Readiness is not data parity, migration completion or deletion proof.

## Release scope

Version 0.8.0 introduced native Elasticsearch/OpenSearch protocol clients, explicit engine selection, bounded response reads and read-only readiness inspection. It does not enable a remote backend by default or certify live vendor-service behavior. Safe data migration/switching and native MongoDB/Weaviate support remain outside this delivered slice.

Native authentication may also be selected with `PALIMPSEST_NATIVE_VECTOR_AUTH_MODE`, `_USERNAME` and `_PASSWORD` (the full common prefix applies). Keep secret values in the service secret manager, never URLs or repository files. Unknown backend selectors produce fixed errors without echoing the value. Remote opt-in accepts explicit boolean spellings only; typos refuse.

## Result integrity and bounds

Native reads and document acknowledgements bind the requested document ID and configured index. Search validates returned vector identity, refuses cross-index hits, timeouts and failed-shard partial results, and never treats them as complete success. OpenSearch readiness also requires enabled kNN settings. Outgoing serialized JSON is capped at 8 MiB before transmission; incoming reads have a separate 8 MiB allocation cap plus one detection byte. The outgoing cap does not promise streaming serialization.

## Version 0.9.0 candidate

The 0.9.0 candidate adds optional official-driver MongoDB and native Weaviate protocols with explicit engine selection, restart-scoped SQLite switch-back, bounded identity-parity reports, native ApiKey/Basic authentication, stricter result binding/partial-search refusal and shared readiness diagnostics. All vendor execution described here is fixture verification only; live services, distributed migration and production remote-backend activation remain unverified. No implicit copy or backfill occurs when switching.

### Reviewed workflow-label expansion

Explicit `expansion_policy={"version":"query-expansion-v2","aliases":["workflow-next-action"]}` selects `next action` / `next_action` equivalence only with ticket context. `git-working-tree-v1` similarly enables lowercase `worktree` / `working tree` with `git` context, excluding quoted/path targets, case-sensitive identifiers, and negated queries. All packs are fixed in a reviewable registry and remain opt-in; see [reviewed lexical alias packs](lexical-alias-packs.md). Exact eligible evidence is preferred, and default matching remains unchanged. This is not arbitrary identifier splitting or semantic search. The frozen artifact study scored baseline memory 3/4 versus ordinary tools and a good summary 4/4; a separate targeted policy-enabled follow-up passed the failed case without changing its original score.

### Native protocol regression isolation

Native backend protocol tests use per-test loopback nodes and drain admitted
request handlers during cleanup. A client timeout does not cancel a write already
admitted by a backend; these tests never retry an uncertain mutation. The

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
