# Restart-scoped backend switching

For the SQLite storage mode, SQLite remains the authoritative memory Store.
The vector databases below are separate, derived enrichment indexes. Selecting
a different index is not a migration, backfill, data copy, or deletion of the
previous index.

This guide changes `PALIMPSEST_NATIVE_VECTOR_BACKEND`, not
`palimpsest-mcp-http --storage-backend`. See [OpenSearch memory authority](opensearch-memory-authority.md#limitations-and-migration)
if you need to change where records are committed and recovered; there is no
automatic migration between authorities.

## Move SQLite facts to OpenSearch

This is an **authority import**, not a vector selector change. Use a pre-initialized dedicated OpenSearch authority. Only eligible facts and verified linear corrections are supported. Unsupported state is refused, not silently dropped. Neither route switches clients. For the opposite direction, see [copy current facts to a new SQLite database](reverse-import.md). The reverse route is more restrictive and is not a rollback for correction histories.

Back up both stores. Drain and fence all writers. Use one operator and a private checkpoint directory outside the database. Configure the [OpenSearch authority environment and embedding provider](opensearch-memory-authority.md#migration) with access to the entire target index. Do not put secrets in command arguments. Review where the embedder will receive content. In Bash, using the default installation:

```bash
cli="$HOME/.local/share/palimpsest/cli/bin/palimpsest"
args=(sqlite-to-opensearch --source-db /absolute/source.sqlite3
      --namespace my-team --workspace my-project --checkpoint /private/import.json)
"$cli" migrate "${args[@]}"
```

The preview reads metadata and search-visible counts without refreshing or writing. Review the scope, index identity, model and planned totals. Confirm the backup and writer fence yourself, then supply the returned `plan_id`:

```bash
"$cli" migrate "${args[@]}" --apply "$PLAN_ID" --writers-stopped
```

A changed plan is rejected. Fresh imports require an empty target after refresh. Keep the checkpoint for replay; after interruption repeat the same command with the same paths and unchanged data. Require `status: verified`, matching planned and verified counts and a successful scoped read before repointing clients. If verification fails, keep clients on SQLite, preserve the checkpoint and investigate the partial target. Never resume both writers. After cutover, reconcile any new writes before reverting. `palimpsest-cli migrate` is an alias.

## Explicit local SQLite

Set these variables before constructing a new ResearchLayer (normally restart
the process):

    PALIMPSEST_NATIVE_VECTOR_BACKEND=sqlite3
    PALIMPSEST_NATIVE_VECTOR_PATH=/absolute/local/derived-vectors.sqlite3
    PALIMPSEST_NATIVE_VECTOR_DIMENSION=768

PATH must be an absolute filesystem path, not a URL, relative path, or :memory:.
The operator must ensure local storage; there is no NFS/locality auto-detection
and no claim that an absolute path proves filesystem locality. Other native
selector variables are rejected for SQLite, including URL, INDEX, and credentials.
Remove stale native selector variables when changing backends.

Without PALIMPSEST_NATIVE_VECTOR_BACKEND, the existing default is unchanged:
ResearchLayer uses PALIMPSEST_VECTOR_DB (or its existing derived SQLite default)
when optional embedding enrichment is enabled and configured. Explicit selection
still uses that same embedding gate; it does not enable embeddings itself.

Explicit SQLite configuration is inert. It opens no database and creates no
files or tables at selection time, including when embeddings are disabled.
Call research.vector_store.initialize() explicitly to create/open a writable
SQLite derived index before enrichment writes. Reads and inspection reopen the
existing database with SQLite mode=ro and never create missing tables. A reopened
store may be read without initialize(); writes still require explicit initialize().
Closing the selected backend closes its writer. The caller owns backend lifetime.

## A -> B -> A, not a runtime hot swap

1. Start ResearchLayer A with the SQLite selector above. Explicitly initialize
   its derived index if needed. Close its vector store when stopping it.
2. Stop A; start a new ResearchLayer B using elasticsearch, opensearch, mongodb,
   or weaviate and that backend construction/configuration contract. Native
   selection makes no startup requests and never implicitly initializes indexes.
3. Provision/initialize B only through the backend explicit operator API. No
   records from A appear on B simply because selection changed. Any independently
   populated destination must be assessed against authoritative expected identities.
4. Stop B, restore the SQLite selector and original PATH, start a new instance A.
   Existing SQLite records can be read back; nothing copied them from B.

Do not assign a new backend on a running ResearchLayer as a switching mechanism.
Switching never invokes the separate [known-key projection command](backend-projection.md),
initializes the target, deletes the old index, or fills a missing corpus.
Model, dimension, content, scope and revision must match current authoritative
expectations before a vector can enrich retrieval.

## Read-only compatibility report

The Python API is parity_report(source, destination, candidates) in
palimpsest.backend_lifecycle. candidates must be a list or tuple of at most 1000
(key, expected_identity) pairs. No key discovery or backend enumeration is done.
Expected identities must include exactly the fields produced by
vector_identity.identity: model_id, dimension, normalized, content_sha256,
namespace, workspace, source_revision, generation_policy. Supply authoritative,
current expectations; do not infer them from the destination being checked.

Matching uses vector_identity.compatible for each store against the expected
identity, including content/model/scope/revision and valid normalized vectors.
Duplicate keys count as ambiguous, never successful. Empty candidate sets are
not ready. Missing, mismatching, unavailable, and ambiguous results are separate
aggregate counts. Store readiness checks must also pass. A report contains only
counts, readiness booleans, and fixed reasons: no keys, endpoints, metadata,
credentials, or provider exception strings. It performs no writes to either store.
It checks compatible identities and component agreement within tolerance, not
exhaustive coverage, identical rankings, or application admission. There is no
cross-store snapshot; quiesce writers for stable results.

Run inspection using the current explicit native selector:

    python -m palimpsest.backend_lifecycle

For a parity report, put a JSON list of [key, complete expected identity] pairs
in a local file (maximum 1 MiB). Configure the destination with the same suffixes
under PALIMPSEST_DESTINATION_VECTOR_ (BACKEND, PATH/DIMENSION for SQLite, or
vendor settings), then run:

    python -m palimpsest.backend_lifecycle --candidates /local/candidates.json

Only the fixed backend factory is used; there is no arbitrary provider-import
argument. No embedding provider is loaded. Exit status is 0 only for ready;
otherwise 1. Missing/malformed configuration is reported without its values.
The CLI does not initialize stores. Readiness is NOT migrated data, evidence of
successful live authentication, exhaustive parity, or deletion proof.

## Cleanup limits

Keep cleanup obligations and custody of prior destinations. The SQLite Store
recognizes only the exact default `SQLiteVectorStore` and the exact native
OpenSearch adapter for tracked cleanup. For OpenSearch, concrete destination
identity, tracked generation and deletion readback must all agree. A changed
target or uncertain earlier write stays pending. The explicit `sqlite3` wrapper,
Elasticsearch, MongoDB and Weaviate do not qualify for that proof. Switching or
a successful parity report cannot discharge obligations or certify erasure
from another destination, replica or backup.

Tests use disposable SQLite databases and loopback vendor protocol fixtures or
fakes only. They establish no live driver authentication or production readiness.

## Readback and readiness guarantees

The explicit SQLite wrapper rejects stored dimension drift and nonunit versioned vectors without rewriting the database. Native and explicit SQLite readiness reports expose backend, dimension, readiness reason and false authoritative/retention-proof flags; they do not disclose endpoints or credentials. Weaviate missing/mismatched/unavailable states use the same structured report rather than requiring callers to interpret vendor errors. Switching remains restart-scoped and does not copy data.

## Bounded parity verification

The candidate parity report compares both complete record identities and stored normalized vector components. Equal metadata alone does not certify equal embeddings. Component comparisons use `rel_tol=1e-7` and `abs_tol=1e-8` to accommodate persisted float rounding. Readiness dimensions, when supplied, must be integers matching each expected record dimension; a contradictory readiness response is a mismatch without reading records.

Candidate keys containing control characters or invalid UTF-8 surrogates, source revisions longer than 4,096 characters and dimensions above 65,536 are refused before any backend inspection. This does not widen the caller-known finite manifest into an exhaustive inventory.

Use `parity_report(..., timeout=seconds)` or the inspection CLI's `--timeout SECONDS` with a candidate file to set a cooperative total deadline from greater than zero through 300 seconds. It is checked between inspections and record reads; remaining records count as unavailable and `deadline_exceeded` prevents a ready result. It cannot interrupt a synchronous driver call already in progress; configure the backend's own timeout too. The default preserves existing behavior without a total deadline.

CLI resource-close failures produce a fixed `cleanup_failed` JSON report and nonzero exit, and remaining stores are still closed. Vendor exceptions, endpoint strings and credentials are not emitted in that report.

Source: [explicit SQLite wrapper and parity CLI](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/palimpsest/backend_lifecycle.py)
and [tracked cleanup capability selection](https://github.com/starhound/palimpsest-memory/blob/14668237d17816b075e2706474c03493dffbe968/palimpsest/vector_lifecycle.py#L38-L69).
