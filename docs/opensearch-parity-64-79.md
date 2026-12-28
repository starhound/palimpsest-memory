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
| Scale: 1k / 10k / 100k comparable remote tiers | Native measurements are recorded in `docs/qualification-80.md` and issue #64 | Not measured in this run | **Open.** No OpenSearch numbers, throughput, latency, memory, disk, quality, or capacity estimate are asserted. Native receipts are not cross-backend evidence. |
| 1M / 10M | Existing native resource gate recorded in `docs/qualification-80.md` | Not run | **Skipped.** No gate bypass or extrapolated remote capacity claim. |

## Reproduction and verification

The live parity test command was `PYTHONPATH=. PALIMPSEST_TEST_OPENSEARCH_PORT=<private-disposable-loopback-port> ~/projects/pal-021-validation/ci/bin/python -B -m unittest tests.test_cognition_opensearch.LiveOpenSearchCognitionTests -v` — **1 test passed**.

The restart test was run with `PALIMPSEST_COGNITION_NODE_PHASE=seed`, then `outage` after stopping only the task-owned OpenSearch Java child, then `recovery` after restarting the same pinned distribution on the same disposable data path. Each phase ran the same unittest selector — **1/1 passed per phase**. The failed first outage attempt did not interrupt the node because it targeted the launcher PID; it was corrected by identifying and stopping the exact Java child owned by this run. No other process was signaled.

Repository ID verified as `1475698456`. Checkout base: `94c99956da288abdeb83be3657ab334aec97e833`. The remote scale benchmark required by #64 remains unimplemented and unverified; this evidence record does not close #64 or #79.
