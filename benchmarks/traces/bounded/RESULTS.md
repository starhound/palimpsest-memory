# Bounded candidate retrieval on the existing 200-case semantic set

Code, thresholds and harness frozen at 2da0440 (`benchmarks/bounded_heldout.FREEZE.sha256`) before sealed data was read.
No tuning on labels; nothing was changed after scoring. Set already seen by earlier arms: **not independent blind confirmation**.
Encoder: pinned all-MiniLM-L6-v2 token states (not ColBERT). Scorer: score_recall.py, sha 9a88a633... (byte-identical). Both traces scorer-valid.

Pipeline: scoped inverted index over encoder wordpieces -> top 10 by sum(1/df) -> token MaxSim on those only -> <=5 -> authority validation.

## True budget (measured, 200 queries)
| item | budget | observed max |
|---|---|---|
| logical reads | 2 (index+vectors in one SQL statement; one authority resolve) | 2 |
| candidates | 10 | 10 (1905 total, mean 9.5) |
| returned | 5 | 5 |
| SQL statements touching vectors | - | 1 per query |
| authority reads | <=10 | 10 per query (1905 total) |
| vector bytes read / query | full scan = 628,948 | p50 41,904, max 49,664 (<=7.9%) |
| posting rows in query-term lists | - | p50 75, max 124 (of 1,602) |
| deadline 150 ms | | p50 15.3, p95 16.6, max 18.1 ms (encode p50 2.1; select+score p50 13.1) |

The scorer's `reads` field counts distinct candidates: each trace has `reads=[n_candidates]` (one entry), so the scorer's
"logical_reads=200" is 1 per case. The real count is 2 (index/vector read + authority resolve of the same <=10 ids).

## Quality
| arm | recall@5 para / zero-overlap / pooled | false returns (50 negatives) | timeouts |
|---|---|---|---|
| bounded_tau (TAU=0.6808, fixed earlier) | 0.44 / 0.00 / 0.293 (44/150) | 0/50 | 0 |
| bounded_noabstain | 1.00 / 0.06 / 0.687 (103/150) | 50/50 | 0 |

Neither arm reaches the 85% pooled recall target. Candidate selection is lexical (wordpiece overlap), so zero-overlap
cases (50) are mostly not retrieved into the 10 slots (3/50 recovered with no abstention); paraphrase cases are recovered fully.
TAU still abstains on most positives (inherited from the earlier synthetic calibration; not retuned). Compared with the
earlier honest full-scan trace (invalid, 0 recall under the budget), the bounded path is budget-valid and its ranking is
unchanged where candidates contain the answer (paraphrase 100% without abstention).

Not measured here: a non-lexical candidate source for zero-overlap queries; a new abstention rule. Both would need new frozen code before reuse of this set.
