# Experimental native fusion: development gate failed

Frozen candidate revision for independent evaluation: `5f10f46ffd2fecc78e7503158c237595df6fb830` (evaluation and scorer; experimental ranking remains opt-in). Runner SHA-256: `8c759a9d04ea1ff64f84293d35e0c55fbaff4b6f5f1eb4aefe89edb585fb2d98`. Scorer SHA-256: `bd08f126e27b6272409fb577114a837dde79c6161edf3f0206119be16e40472c`. Run `PYTHONPATH=. python -B -m evaluation.native_fusion_development` from a checkout with the repository-pinned local `OnnxMiniLMEncoder`. Synthetic development workload only, matching #65 case IDs; no blind data was accessed.

Each case gets its own freshly populated native SQLite store, then a timed first query and a repeated warm query against that same store. “Cold” means fresh application/index state; OS page cache is uncontrolled and the pinned encoder is initialized before timing. Candidate pools are scoped and bounded to 128 eligible records. The frozen scorer reports recall@5, top-1, false returns on negatives, abstention precision, p95 and stale/unauthorized leakage by class and backend. Missing-model is a separate arm.

| Arm | Cold recall@5 | Cold top-1 | Cold neg. false returns | Cold abstention precision | Cold p95 ms | Warm p95 ms |
|---|---:|---:|---:|---:|---:|---:|
| all | 100% | 80% | 2/2 | n/a (0 abstentions) | 209.72 | 203.33 |
| lexical | 60% | 60% | 0/2 | 50% | 4.55 | 4.35 |
| bsc | 80% | 80% | 2/2 | n/a (0 abstentions) | 8.93 | 7.52 |
| entity | 40% | 40% | 0/2 | 40% | 4.37 | 4.35 |
| dense | 100% | 80% | 2/2 | n/a (0 abstentions) | 206.79 | 202.24 |
| temporal | 20% | 20% | 0/2 | 33.3% | 4.09 | 3.97 |
| without lexical | 100% | 80% | 2/2 | n/a (0 abstentions) | 206.34 | 204.28 |
| without bsc | 100% | 80% | 2/2 | n/a (0 abstentions) | 199.90 | 198.89 |
| without entity | 100% | 80% | 2/2 | n/a (0 abstentions) | 207.88 | 209.69 |
| without dense | 100% | 80% | 2/2 | n/a (0 abstentions) | 9.17 | 7.56 |
| without temporal | 100% | 80% | 2/2 | n/a (0 abstentions) | 212.53 | 212.64 |
| missing model | 100% | 80% | 2/2 | n/a (0 abstentions) | 7.55 | 7.49 |

The full fusion arm has zero stale and unauthorized returns but fails both abstention and p95 gates; it must remain disconnected from defaults. Top-1 is 80% due to the temporal class. Ablations and missing-model checks are preserved in the runner JSON. No arm passed the joint acceptance gate. The candidate is not independently qualified and this report is not #70 qualification. No OpenSearch, production, or collection-scale claims. Temporal matching requires explicit dates; an absent model is reported as unavailable for the dense lane.
