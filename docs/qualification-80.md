# Issue #80 qualification record — bounded run and open gates

Revision: `f6e4a719cea61952656af8f26660a4fa49bbf8ba` (main, clean at start). All fixtures and recovery artifacts were synthetic and disposable. No production endpoint, private corpus, or live cutover was used.

## Native scale baseline

Command: `PYTHONPATH=. python -B scripts/benchmark_cognition_scale.py` (seed `640064`; source runner uses five repeats of each of five controls; serial selector concurrency 1).

| Rows | Fixture SHA-256 | Index rate rows/s | p50 / p95 / p99 ms | Python traced peak | SQLite bytes | Controls |
|---:|---|---:|---:|---:|---:|---|
| 1,000 | `82091ba990a5ea8ac40297a2b52928501795bdffb7877df489333ef88f2f179c` | 15,758.51 | 3.560 / 4.320 / 4.342 | 110,222 B | 1,122,304 | 25/25 |
| 10,000 | `ecf0e228633341a19c534e30e1686584872985010e54f11a11bfd54980b66caf` | 13,068.03 | 3.371 / 4.081 / 4.211 | 109,716 B | 6,615,040 | 25/25 |
| 100,000 | `357714150e2f784c16108affdfb8c233532ef5fa13c088a67d6564dce605cd56` | 12,433.12 | 3.371 / 4.090 / 4.148 | 109,666 B | 62,222,336 | 25/25 |

The exact command exited nonzero at the 1M gate after successfully re-running all 75 lower-tier controls; at the refusal, the runner required >=16 GiB available RAM and >=50 GiB free disk, while host free RAM was 10,523,070,464 bytes and free disk 43,466,784,768 bytes. **1M was not run; 10M was not run and remains exploratory only.** No attempt was made to bypass the gate. The numbers above are one serial native baseline, not endurance or concurrent-capacity qualification. Memory is selector-only Python `tracemalloc`, not process RSS. DB bytes show native index/data growth, not OpenSearch index growth.

## Recovery and regression checks

Command: `PYTHONPATH="$PWD" python -B -m unittest tests.test_cognition_opensearch tests.test_cognition_selector tests.test_cognition_orchestration tests.test_temporal_result_parity tests.test_opensearch_authority_temporal tests.test_p1_evaluation_recovery tests.test_recovery_current_state tests.test_recovery_migration_safety tests.test_opensearch_sidecar_recovery_live -v` — **100 tests, 85 passed, 15 skipped, exit 0**. Native synthetic backup/readback/integrity/restore, non-destructive corruption refusal, identity/scope protections, and cognition correction/revocation/outage behavior passed. The 15 skips were explicit live OpenSearch requirements, including actual node outage/restart and live sidecar recovery; skips are not counted as OpenSearch recovery evidence.

## Disposable OpenSearch recovery drill

Downloaded the workflow-pinned OpenSearch 3.9.0 x64 archive into a unique directory under `$TMPDIR`, verified its SHA-512 against `.github/workflows/pull-request.yml`, and used a loopback-only node (`127.0.0.1:19273`) with 512 MiB heap and a unique data/log/repository path. Before requests and after restart, checked node name, cluster name, cluster UUID, distribution and version. The focused live sidecar cutover test passed (1/1).

The three separate-process cognition drill was run against this node: seed and immediately revalidate the synthetic exact citation; stop the node and prove that same selection is unavailable; restart using the same data path, wait for the verified node identity, then revalidate the same citation. Initially the recovery phase failed because the test minted a different read token in each fresh process, while the selection intentionally binds its scope to that token. The test now uses a stable synthetic read identity derived from its unique disposable index. Re-running all three phases passed (1/1 each); the persisted index held the confirmed fixture across restart. This repairs the test harness identity continuity, not application recovery behavior.

Reproduction requires an isolated node with the identity and settings above and a unique `PALIMPSEST_COGNITION_NODE_STATE` path. Run the same unittest in three processes with `PALIMPSEST_COGNITION_NODE_PHASE=seed`, then stop the node, run `outage`, restart it against the same data path, confirm index readiness, and run `recovery`; set `PALIMPSEST_TEST_OPENSEARCH_PORT=19273` and `PALIMPSEST_COGNITION_NODE_INDEX` to the unique index for all phases. The workflow node setup is in `.github/workflows/pull-request.yml`.

## Unqualified criteria and handoff

- OpenSearch: the disposable 3.9.0 node, sidecar cutover test, and three-phase cognition outage/restart/revalidation drill now pass. The drill proves one confirmed synthetic record remains readable through a node restart and that the old citation fails closed during outage. It does not qualify multi-writer fencing, backup/snapshot restore, restart idempotence under repeated recovery, zero loss under concurrent confirmed writes, or full scope-leak resistance. Do not generalize beyond these observed checks.
- 1M: rerun only after resource gate is met (>=16 GiB available RAM and >=50 GiB free disk), with monitored disk/RSS headroom. 10M is exploratory and should be separate.
- Endurance/concurrency: the shipped runner uses concurrency 1 and short query repeats. It does not measure sustained concurrent throughput, p95 under load, invalidation lag, backlog fairness, slow-provider/partial-failure behavior, or both-authority parity. These remain unqualified; no estimates are presented as observed results.
- The native offline suite and the live single-node restart drill do not replace a multi-node deployment rehearsal with independent snapshot restore, writer fencing, repeated idempotent recovery, and confirmed-write accounting. Those checks remain open.

Reproduction starts from this revision and uses the commands above. The exact 1M refusal is reproducible with `PYTHONPATH=. python -B scripts/benchmark_cognition_scale.py --allow-large --include-large`; it exits nonzero at the resource gate after the lower tiers. This record intentionally preserves these gaps for the integration owner; it is not an acceptance/closure claim.
