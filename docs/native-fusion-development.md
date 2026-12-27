# Experimental native fusion: development gate failed

Run `PYTHONPATH=. python -B -m evaluation.native_fusion_development` from a checkout with pinned local MiniLM. New synthetic development workload matching #65 case IDs, not a blind set. Fixture and runner SHA-256: `457b99d32f2bec46f35208221e4bbccd3584818b7657f044f118382c596f0a32`. Scorer: `b467cc373522b4a1b3bc572da1d665da60c4a7a2661d71e793e38a95b34c702f`.

Fresh native SQLite store per arm, no prebuilt vector index or encoder reuse across queries. Five positive queries including one requiring both citations, two negatives. Nearest-rank p95 is the slowest of seven calls including final authorization, excluding the independent audit. IDs vary so ties and timings can vary. JSON includes per-class metrics.

| Arm | Recall@5 | Negatives with candidates | p95 ms |
|---|---:|---:|---:|
| all | 100% | 2/2 | 231.7 |
| lexical | 60% | 0/2 | 4.3 |
| bsc | 80% | 2/2 | 7.2 |
| entity | 40% | 0/2 | 4.3 |
| dense | 100% | 2/2 | 254.2 |
| temporal | 20% | 0/2 | 4.2 |
| without_lexical | 100% | 2/2 | 200.3 |
| without_bsc | 100% | 2/2 | 210.8 |
| without_entity | 100% | 2/2 | 230.4 |
| without_dense | 100% | 2/2 | 10.4 |
| without_temporal | 100% | 2/2 | 217.9 |
| missing_model | 100% | 2/2 | 7.7 |

No arm passed all gates. Full fusion returned unrelated eligible candidates on both negatives. No stale or unauthorized results were observed. Keep this proposer disconnected from default recall and blind evaluation pending abstention and latency qualification. The reference path refuses pools over 128 eligible records. Temporal matching requires explicit dates. Missing-model control uses an empty model directory. No OpenSearch or production claims.
