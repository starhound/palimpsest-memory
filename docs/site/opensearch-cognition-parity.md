# Cognition authority parity: SQLite and OpenSearch

This matrix describes the current bounded cognition contract. OpenSearch is an explicit authority, not a cache that silently falls back to SQLite. Select an authority explicitly; failed/unavailable OpenSearch operations return unavailable or configuration status and do not transfer ownership or migrate records. The opt-in cognition coordinator must be enabled explicitly; this does not alter default retrieval.

| Capability | SQLite authority | OpenSearch authority | Qualification / boundary |
|---|---|---|---|
| Selection limits | Bounded candidate and result limits | Bounded candidate and result limits; per-route cap is 32 and total route count is bounded before validation | See selector/orchestration tests; values and truncation semantics are not a promise of identical ranking |
| Exact revision checks | Retained revision and content digest validation | Requires exact-revision metadata capability; selected record is inspected and revision-bound | If capability is absent/withdrawn or metadata is invalid, return unavailable; never substitute a latest/approximate record |
| History | SQLite retained revision history | Supported only through explicit retained-revision authority operations | General SQLite audit/history tables are not inferred from OpenSearch; unsupported history surfaces remain unsupported |
| Retrieval | Native SQLite retrieval and cognition selection | Authority retrieval via explicit OpenSearch-backed tools; exact metadata gates selected evidence | Ranking/index semantics may differ; no cross-backend equivalence claim absent independent benchmark qualification |
| Sidecar behavior | SQLite-owned sidecars and local lifecycle | Sidecar-backed cognition requires explicit configured bridge and exact metadata; missing bridge is `needs_configuration` | No implicit creation, migration, ownership transfer, or SQLite fallback |
| Opt-in metadata | Native exact revision metadata | Exact revision metadata is separately capability-discovered and opt-in | A missing or withdrawn capability fails closed; do not cache an opt-in grant across capability withdrawal |
| Corrections / expiry | SQLite revision and temporal rules | OpenSearch authority correction and temporal selection are available through the explicit authority API | Expired or revised selected evidence must be excluded/rejected at final validation |
| Concurrency / outage | SQLite transaction behavior | OpenSearch write conflicts and service outage are explicit errors; callers must retry/reconcile as documented | This source-level matrix is not a claim that live-node scenarios were run in this environment |

## Explicitly unsupported / non-equivalent

OpenSearch does not become the owner of SQLite-only lifecycle, trust, rehearsal, staleness, entity-identity, filtered-audit, or BSC projection-status tables merely because the authority is enabled. The bounded backend inventory is authoritative for handler-level support; unsupported operations must remain explicit errors/status, not route to SQLite. Migration/export/import are separate operator actions and are not triggered by cognition selection, outage, or authority configuration.

## Reproduction and qualification status

```sh
PYTHONPATH="$PWD" python3 -B -m unittest \
  tests.test_cognition_opensearch tests.test_cognition_selector \
  tests.test_cognition_orchestration tests.test_temporal_result_parity \
  tests.test_opensearch_authority_temporal
```

The repository CI wrapper supplies the disposable OpenSearch 3.9.0 loopback authority and requires each selected live test to execute without skips. Live tests assert the expected disposable cluster identity and use per-test unique indexes; they must never target a shared or production cluster. Cognition-specific exact-revision, scope, correction, and recovery of a synthetic client-transport interruption are exercised against a real disposable OpenSearch authority. The broader live authority suite covers correction, expiry and concurrent writes. A cognition-specific OpenSearch-node outage/recovery case is still pending; the synthetic transport interruption is not a substitute. **Exact-head hosted execution has not yet been observed for this candidate.** The 1k/10k/100k native benchmark comparison requested by #64/#84 also remains unmeasured until matching disposable runs record fixture digests, controls and measurements; do not infer a quality pass from the parity matrix.
