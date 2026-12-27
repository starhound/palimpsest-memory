# Retrieval acceptance protocol v0.22

This is an opt-in, standalone scorer; it does not alter runtime retrieval. `evaluation/retrieval_acceptance_v022.py` freezes the protocol version, thresholds and seven authored synthetic development cases. The canonical development identity is the module's `DEVELOPMENT_DATASET_SHA256`, computed from canonical JSON (sorted keys, compact separators) of `DEVELOPMENT_CASES`.

Run from the checkout root:

```sh
PYTHONPATH=. python3 -B -m unittest tests.test_retrieval_acceptance_v022
```

The Python interface is `evaluate(cases, rows)`. Supply each case with `id`, `class`, `answerable`, and `expected_ids`; supply exactly one row per case with `case_id`, `backend`, `returned_ids` (rank order), `latency_ms`, `stale_returns`, and `unauthorized_returns`. It rejects missing, duplicate, malformed or non-finite inputs. Recall@5 is a hit when an expected identifier appears in the first five results. Any result for an unanswerable negative counts as a false return, including an ineligible candidate. Reports contain aggregate, per-class and per-backend metrics.

The multi-hop case requires its full two-source chain in the first five results. Per-class latency and violation totals use only that class's rows. Subset calls remain useful for descriptive metrics but cannot qualify: a qualification run must match the frozen development case identities and every backend must contain the complete case set. Independent holdout acceptance additionally requires the evaluator to bind the exact candidate, scorer, protocol, threshold and dataset identities in its controlled record; validating digest syntax alone does not establish qualification.

Acceptance is conjunctive: recall@5 >= 0.85, zero returned candidates on negatives, nearest-rank p95 latency strictly below 150 ms, and zero stale and unauthorized returns. A result passing some but not all gates is rejected.

## Independent holdout boundary

The implementation team must not author or inspect blind holdout content. The independent evaluator owns the fresh holdout and its identity. Before any scoring, the evaluator must publish/retain an independently controlled manifest containing exactly `schema_version` (`retrieval-holdout-manifest-v1`), nonempty `dataset_id`, and lowercase 64-character SHA-256 values for `dataset_sha256`, `scorer_sha256`, and `protocol_sha256`. Call `validate_holdout_manifest` on manifest metadata only; it never opens a corpus or follows a path. Missing/invalid hashes fail closed. The manifest schema does not authorize this team to obtain holdout bytes. Freeze the scorer/protocol revision and thresholds alongside the independent dataset digest before scoring; preserve the evaluator's signed/controlled record outside this development checkout.

The synthetic fixture demonstrates scorer behavior only. It is not evidence of independent holdout performance, latency on any real backend, or a release/cutover decision.
