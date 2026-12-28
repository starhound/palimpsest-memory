# OpenSearch parity and scale evidence — #64 / #79

Revision tested: `94c99956da288abdeb83be3657ab334aec97e833` (main). Synthetic fixtures only. The disposable OpenSearch distribution was official 3.9.0 and its SHA-512 matched the value pinned in `.github/workflows/pull-request.yml`. No existing service, production endpoint, private corpus, or live data was used.

## Evidence matrix

| Contract / scenario | Native/offline evidence | Disposable live OpenSearch evidence | Result / limit |
|---|---|---|---|
| Selection and exact revision binding | `tests.test_cognition_opensearch.OpenSearchCognition.test_snapshot_times_filter_at_final_cutoff_and_bind_revision` | `tests.test_cognition_opensearch.LiveOpenSearchCognitionTests.test_live_exact_mcp_cognition_selection_scope_correction_and_outage` | Live test passed. Exact MCP read path and revision-bound selection exercised. |
| Scope denial | Native cognition parity coverage | Same live test, foreign-workspace read attempt | Live test passed; wrong-scope request refused. |
| Correction invalidation | Native cognition parity coverage | Same live test, correction followed by revalidation | Live test passed; stale selection changed, refreshed selection revalidated. |
| Expiry / retention invalidation | `tests.test_temporal_result_parity` and `tests.test_opensearch_authority_temporal` | Same live test, retention cutoff moved into the past | Live test passed; revalidation became unavailable. |
| Concurrent writes | Native tests cover selector behavior, not remote write throughput | Same live test, four parallel synthetic writes | Live test passed; four distinct IDs returned. This is not a throughput or multi-node concurrency qualification. |
| MCP transport outage | Native/offline refusal coverage | Same live test with the isolated MCP transport made unavailable | Live test passed; selection failed closed and became usable after transport recovery. This is not a node outage. |
| OpenSearch node outage and restart | Native recovery tests do not establish remote persistence | `tests.test_cognition_opensearch.LiveCognitionNodeRestartTests.test_same_scoped_citation_is_unavailable_during_node_outage_and_recovers`, run as separate `seed`, `outage`, and `recovery` processes against one disposable node/data directory | Seed passed; outage passed after stopping the owned node process; recovery passed after restarting 3.9.0 against the same data directory. One synthetic citation survived this single restart. No snapshot restore, repeated-recovery idempotence, writer fencing, or zero-loss concurrent-write claim. |
| Scale: 1k / 10k / 100k comparable remote tiers | Native measurements are recorded in `docs/qualification-80.md` and issue #64 | All five controls passed on each tier; see below | Real OpenSearch with an in-process MCP transport, not network latency. Native receipts are not cross-backend evidence. |
| 1M / 10M | Existing native resource gate recorded in `docs/qualification-80.md` | Not run | **Skipped.** No gate bypass or extrapolated remote capacity claim. |

## Reproduction and verification

The live parity test command was `PYTHONPATH=. PALIMPSEST_TEST_OPENSEARCH_PORT=<private-disposable-loopback-port> python -B -m unittest tests.test_cognition_opensearch.LiveOpenSearchCognitionTests -v` — **1 test passed**.

The restart test was run with `PALIMPSEST_COGNITION_NODE_PHASE=seed`, then `outage` after stopping only the task-owned OpenSearch Java child, then `recovery` after restarting the same pinned distribution on the same disposable data path. Each phase ran the same unittest selector — **1/1 passed per phase**. The failed first outage attempt did not interrupt the node because it targeted the launcher PID; it was corrected by identifying and stopping the exact Java child owned by this run. No other process was signaled.

## Matched OpenSearch measurements

Linux x86-64, Python 3.14.4, one loopback OpenSearch 3.9.0 JVM (768 MiB heap, two active processors), zero replicas, synthetic two-dimensional embeddings. Fixture seed 640064, concurrency one. Five repeats of each Native control: beyond-prefix, absent answer, stale revision, current replacement and cross-scope. Both authorities used the same input digests as `docs/qualification-80.md`. The cross-scope record lives in a separate scope-bound index and must be readable there. The stale and cross-scope checks test exclusion, not relevance of every other result.

| Rows | Input SHA-256 | Fixture rows/s | p50 / p95 / p99 ms | Python peak bytes | Primary bytes | Correct |
|---:|---|---:|---|---:|---:|---:|
| 1000 | `82091ba990a5ea8ac40297a2b52928501795bdffb7877df489333ef88f2f179c` | 255.91 | 275.275 / 481.553 / 498.04 | 4523305 | 370312 | 25/25 |
| 10000 | `ecf0e228633341a19c534e30e1686584872985010e54f11a11bfd54980b66caf` | 2014.58 | 282.876 / 472.833 / 483.749 | 3299314 | 3183322 | 25/25 |
| 100000 | `357714150e2f784c16108affdfb8c233532ef5fa13c088a67d6564dce605cd56` | 9701.43 | 296.056 / 554.722 / 603.814 | 5630494 | 31308646 | 25/25 |

Timing covers `Authority.select`, including exact metadata and the in-process MCP adapter. Nonempty selections also undergo separate untimed current revision revalidation. Empty selections must be complete; they have no pins to revalidate. Python peak is traced during querying, not JVM RSS. Primary storage sums both indices at measurement time. Fixture ingestion uses batches of 500 production-serialized documents and individual authoritative writes for the controls, including a real correction. This is not per-write production throughput or a ranking qualification. No inference about the 1M or 10M tiers.

Run only against a newly created private disposable node named `disposable-scale64-node`, cluster `palimpsest-authority-contract-test`. Verify the node PID and UUID against the owned process before running. The runner creates unique indices, rechecks identity before cleanup and removes only those indices. Use the repository CI Python environment:

```sh
for size in 1000 10000 100000; do
  python -B -m scripts.benchmark_cognition_opensearch --port "$PORT" --cluster-uuid "$CLUSTER_UUID" --size "$size"
done
```

Runner SHA-256: `4c3de73629b071515f0d1368be8b2477817924cdd76e9542a872a9c0c043f8d1`. See `docs/site/opensearch-cognition-parity.md` for unsupported capabilities and ownership boundaries.
