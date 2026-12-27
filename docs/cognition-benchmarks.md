# Synthetic cognition scale benchmark

Run from the checkout with `PYTHONPATH=. python3 -B scripts/benchmark_cognition_scale.py`. It uses the real `Store` and `cognition.Native.select` paths, writes only deterministic synthetic rows to uniquely named disposable SQLite files, and removes each tier's temporary home at exit. Default seed: `640064`; fixture SHA-256 is over canonical compact JSON tuples. No network or live service is used.

## Measured native baseline

Linux 7.0.0-48-generic x86_64, Python 3.14.4. Tiers ran sequentially; concurrency 1; each of five controls was queried five times per tier. Percentiles cover the 25 selector calls. Retrieval quality is 25/25 expected outcomes: the beyond-prefix answer and exact superseding revision are returned, while absent, superseded old-revision text, and a matching record in the other workspace are excluded. The current superseding revision and cross-scope record were separately read as eligible in their own scope; the selected positive identities were checked against exact IDs and revisions. Memory is Python `tracemalloc` peak during selector calls (not total RSS, SQLite native allocation, or seed-time memory). Disk is the disposable native DB plus SQLite sidecars after retrieval.

| Rows | Seed | Fixture SHA-256 | p50 ms | p95 ms | p99 ms | Correct | Python peak bytes | DB bytes | Seed/index rows/s | Concurrency |
|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 640064 | `82091ba990a5ea8ac40297a2b52928501795bdffb7877df489333ef88f2f179c` | 3.348 | 4.227 | 4.227 | 25/25 | 109,618 | 1,118,208 | 14,949.99 | 1 |
| 10,000 | 640064 | `ecf0e228633341a19c534e30e1686584872985010e54f11a11bfd54980b66caf` | 3.370 | 4.092 | 4.093 | 25/25 | 109,668 | 6,610,944 | 12,464.95 | 1 |
| 100,000 | 640064 | `357714150e2f784c16108affdfb8c233532ef5fa13c088a67d6564dce605cd56` | 3.525 | 4.702 | 5.283 | 25/25 | 109,718 | 62,214,144 | 12,418.28 | 1 |

Measured environment at run start: 3,659,694,080 bytes available RAM and 12,607,434,752 bytes free disk. Resource headroom can vary between runs; the benchmark is sequential and checks disk/RAM before every enabled tier. The stale control creates an actual `Store.correct` successor and requires abstention on the superseded old text; a separate query requires the current successor's exact `(id, revision)`. The beyond-prefix target is the last fixture row, rather than an early-prefix shortcut. The cross-scope row is verified readable in workspace `scope-b` before the `scope-a` selector must exclude its exact ID.

## Capacity planning and skipped sizes

The runner emits linear planning estimates from measured 100k throughput and selector-only Python peak: 1M ≈80.5 seconds indexing and ≈1.10 MB traced selector peak; 10M ≈805.3 seconds and ≈10.97 MB. These are rough extrapolations only: they exclude DB/index growth and SQLite/native/process memory, and are not capacity qualifications. **1M and exploratory 10M were skipped.** They can only be selected with `--allow-large --include-large`; the runner requires at least 16 GiB available RAM and 50 GiB free disk before starting any >100k tier. Assess actual storage and RSS before proceeding. Current environment did not meet this gate.

## Remote baseline and limitations

Remote baseline: **skipped**. No locally available disposable OpenSearch distribution or container image was found; this run did not download software or contact an endpoint. The remote and native results therefore are not comparable yet. No retrieval-selection change is proposed from these measurements. Native measurements establish only behavior and timing for the selected synthetic controls and serial workload, not general recall quality, concurrent capacity, or production sizing. Run a separately provisioned loopback OpenSearch baseline with the same seed, fixture digest, controls, and workload before making native-vs-remote selection claims.
