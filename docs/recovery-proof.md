# Independent Cognition recovery proof

## Coverage

`tests/test_cognition_recovery_proof.py` exercises the real SQLite `Store` on disposable data. Four child interpreters per round call `Store.remember` for a total of 48 unique request IDs across three rounds. The test records the returned memory IDs, forces one owned child to exit immediately after commit/ack (`exit 73`), reopens and verifies the full committed prefix after each group, replays all IDs idempotently, and checks workspace-scoped visibility. The test uses a temporary directory and removes only that directory.

The native OpenSearch proof is built on the existing opt-in snapshot suite (`tests.test_opensearch_snapshot_restore_live`) and the private two-node runner `scripts/memory_restore_drill.py`. The suite covers native snapshots, restore to different indices on a different cluster UUID, post-snapshot divergence, restored point-in-time state, scope mismatch denials, and MCP reader/workspace/write-credential controls. The runner verifies version/identity, installs a native index write block as the original-writer fence, confirms a write is rejected and the pre-fence acknowledged document is unchanged, clears the block, and tests persistence after a node restart. It records each `Popen` handle, tests readiness, and terminates only those handles. Its data, logs, and dedicated filesystem repository live in a temporary directory.

The runner also issues 12 concurrent-group `OpenSearchAuthority.remember` requests across four workers. After all acknowledgments it kills the owned JVM, reopens the same data, then performs two normal restarts. Each time it verifies the cluster identity, exact content and IDs, replay without duplication and wrong-workspace denial. The process ID reported by the node must match the child before admission. The snapshot tests are separate from this crash drill.

## Run

Run the focused, always-safe proof:

```sh
PYTHONPATH=. python -B -m unittest -v tests.test_cognition_recovery_proof
```

For isolated live OpenSearch coverage, first obtain the official OpenSearch 3.9.0 Linux x64 archive and verify the exact SHA-512 pinned in `.github/workflows/pull-request.yml` (`a70e52a93ad66d9497dd734f5cc48eb4a8a8c4a92c47491a7ad0f1a898383d11c2948d4ba4159b2361d961bf221efa0fd02084e6389532df960b1ebe0c0a2099`). Extract it locally, then run:

```sh
PYTHONPATH=. python -B scripts/memory_restore_drill.py /absolute/path/to/opensearch-3.9.0 --authority-tests
```

The runner requires the restore fixture's HTTP port `19273` to be free on both loopback addresses and selects a free pair of transport ports in its private range. Verify the fixed HTTP port is unused before launching; the runner fails closed if it is occupied. No existing service should be targeted. Do not run the live suite directly against an unowned cluster. The native restore tests default to safe skips without the explicit port opt-in.

## Limits

The fence is an OpenSearch index write block, not a distributed application lease. The abrupt termination happens after acknowledged writes; it does not classify requests in flight or simulate power loss. JVM heap is capped at 512 MiB per node. Use a disposable filesystem with monitored headroom.
