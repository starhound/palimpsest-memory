# Retrieval acceptance protocol v0.22

This is an opt-in, standalone scorer; it does not alter runtime retrieval. `evaluation/retrieval_acceptance_v022.py` freezes the protocol version, thresholds and seven authored synthetic development cases. The canonical development identity is the module's `DEVELOPMENT_DATASET_SHA256`, computed from canonical JSON (sorted keys, compact separators) of `DEVELOPMENT_CASES`.

Run from the checkout root:

```sh
PYTHONPATH=. python3 -B -m unittest tests.test_retrieval_acceptance_v022
```

The Python interface is `evaluate(cases, rows)`. Supply each case with `id`, `class`, `answerable`, and `expected_ids`; supply exactly one row per case with `case_id`, `backend`, `returned_ids` (rank order), `latency_ms`, `stale_returns`, and `unauthorized_returns`. It rejects missing, duplicate, malformed or non-finite inputs. Recall@5 is a hit when an expected identifier appears in the first five results. Any result for an unanswerable negative counts as a false return, including an ineligible candidate. Reports contain aggregate, per-class and per-backend metrics. Each aggregate (including each class) reports case and answerable counts, recall@5, top-1 accuracy, false returns on negatives, abstention count and precision, p95 latency, stale returns, and unauthorized returns. `by_class` is emitted for descriptive subset calls too; that does not make a partial run qualifying evidence.

The multi-hop case requires its full two-source chain in the first five results. Per-class latency and violation totals use only that class's rows. Subset calls remain useful for descriptive metrics but cannot qualify: a qualification run must match the frozen development case identities and every backend must contain the complete case set. Independent holdout acceptance additionally requires the evaluator to bind the exact candidate, scorer, protocol, threshold and dataset identities in its controlled record; validating digest syntax alone does not establish qualification.

Acceptance is conjunctive: recall@5 >= 0.85, zero returned candidates on negatives, nearest-rank p95 latency strictly below 150 ms, and zero stale and unauthorized returns. A result passing some but not all gates is rejected.

## Independent holdout boundary

The independent path is `evaluation/independent_offline_v022.py`. It is not a hidden-holdout loader. Independent input contains exactly `cases` and `corpus`; predictions, latency, and violation counts are never caller-provided. The evaluator validates the entire fixture digest and exact current scorer/protocol/candidate file hashes before running Native. Each case executes separately in a temporary local store via Native `fused_candidates(..., abstain=True)`, with private other-owner records used as ineligible distractors. Only returned records are measured; latency is measured around execution, and staleness/authorization violations are derived from snapshots and corpus eligibility. Native is the only supported backend. The dataset digest binds case queries, evidence, corpus payloads, and eligibility before candidate execution. Negative classes must be unanswerable with no expected IDs; multi-hop cases require at least two unique expected evidence IDs. The canonical `evaluate(cases, rows)` is development-only and accepts only frozen development case identities. No actual holdout may be accessed or authored without independently controlled custody, dataset freeze before candidate execution, and an authorized independent scoring operator. Synthetic fixtures are not acceptance evidence for a real backend.

The independent operator freezes exactly eight manifest fields before scoring: `schema_version` (`retrieval-holdout-manifest-v1`), `dataset_id`, `dataset_sha256` (the canonical compact, sorted-key JSON digest of the input), plus the five `current_bindings()` fields: `scorer_sha256`, `protocol_sha256`, `candidate_sha256`, `thresholds_sha256`, `development_dataset_sha256`. Retain the manifest independently of the checkout. Never share the fixture with implementers. Each corpus item has `id`, `payload` and Boolean `eligible`; its event time is noon UTC on January 1, 2024 plus its zero-based position in days. Include a private record targeted by the ineligible query. Each case adds `query` and `evidence` strings to the development case schema, using fresh identifiers.

Run `python -B -m evaluation.independent_offline_v022 FIXTURE MANIFEST --authorize-independent-offline` in an isolated checkout with the pinned encoder. This explicit flag is not proof of independent custody. Each query runs cold and immediately warm; both must pass and return identical decisions. Model setup is timed separately. Exit 2 means no qualification, including missing encoder. Publish aggregate metrics only.

The synthetic fixture demonstrates scorer behavior only. It is not evidence of independent holdout performance, latency on any real backend, or a release/cutover decision.
