# Concurrent synthetic workload

Two continuously requesting workers per authority, 65 seconds requested, Linux x86-64, Python 3.14.4. Runs overlapped on one host. OpenSearch 3.9.0 used a single disposable loopback JVM (512 MiB heap, two active processors), zero replicas, synthetic constant embeddings. A pair is one acknowledged remember followed by a search returning without exception; it is not a relevance test. Invalidation and fault probes run separately before the timed loop.

| Authority | Elapsed s | Pairs / write acks | Failures | Pairs/s | p50 / p95 / p99 ms | Worker counts | Min/max | Peak traced bytes | Storage growth bytes |
|---|---:|---:|---:|---:|---|---|---:|---:|---:|
| native | 65.066 | 1931 / 1931 | 0 | 29.678 | 64.795 / 109.496 / 137.387 | [963, 968] | 0.9948 | 471135 | 4173824 |
| opensearch | 65.539 | 128 / 128 | 0 | 1.953 | 1018.144 / 1063.794 / 1248.262 | [64, 64] | 1.0 | 714365 | 119581 |

Storage is SQLite file growth or OpenSearch primary store growth, not allocated capacity. Python peak excludes JVM memory. Min/max includes idle workers; it measures service balance under continuous demand, not all queue scheduling policies. Both authorities refused a foreign workspace read. Correction and forget acknowledgement to first successful verification took 2.60 / 4.16 ms on SQLite and 15.70 / 12.89 ms on OpenSearch. These are single direct readback bounds, not distributed cache invalidation percentiles. The coordinator withheld partial evidence on injected delay and second-route I/O failure. The fault adapter is synthetic, not a network partition. This run did not qualify the million-record tier.

Use a new absent data directory per run. Only use an owned disposable loopback process after checking its PID and UUID. Never point this runner at a shared service.

```sh
python -m scripts.qualify_authority_endurance --seconds 65 --workers 2 --authority native --data-dir "$NATIVE_DIR"
python -m scripts.qualify_authority_endurance --seconds 65 --workers 2 --authority opensearch --data-dir "$REMOTE_DIR" --opensearch-port "$PORT" --opensearch-cluster-name palimpsest-authority-contract-test --opensearch-cluster-uuid "$UUID"
```
