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

## OpenSearch bridge timing fields

Run the [disposable-node procedure](opensearch-parity-64-79.md#reproduction-and-verification)
with the same seed, fixture digest, concurrency and controls. The opt-in
`scripts/benchmark_cognition_opensearch.py` runner preserves the aggregate
`latency_ms` distribution for `Authority.select`. `matched_control_latency_ms`
reports sample count and p50/p95/p99 for each control; with five repeats both
upper percentiles are the maximum, not a stable estimate of tail latency.

`authority_rpc` counts and times actual in-process MCP bridge calls around
`TestClient.post`, excluding setup snapshots. It reports each tool and stage:
`candidate_discovery` is `memory_search_hybrid`, `candidate_validation` covers
`memory_inspect` and `memory_select_retained_revision`, and `preflight` covers
`memory_health` and `tools/list`. The top-level counts include both phases.
Use `phases.selection` when attributing selector time. `phases.post_selection`
is the separate current-revision check on nonempty selections **outside** that
timer. No call is inferred from the number of records returned.

Each phase also reports `backend` durations and call counts observed directly
around the primary OpenSearch client's `_request`: search, source read (document
or multi-get), identity (index, mapping or cluster), and other. They include
client serialization, loopback transport, server work and decoding, not just
server execution time. These calls are **nested** inside the RPCs, including
source reads within discovery. Do not add the two totals. Selector time includes
trace overhead. Instrumentation is confined to the serial benchmark; it stores
no raw document IDs, query bodies or request paths.

## Original native-only run and limitations

The initial run above skipped the remote baseline. Later, separately provisioned
[OpenSearch measurements](opensearch-parity-64-79.md#matched-opensearch-measurements)
used the same synthetic selection controls. These workloads do not establish
end-to-end fused recall quality, concurrent capacity or production sizing.
