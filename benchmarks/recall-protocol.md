# Recall lab — exploratory, not a release gate

Run `python -m benchmarks.bench_facet_probe` from this checkout. The 24 templated, 24 unmatched and 17 negative probes are development data, not blind evaluation. Score source IDs and revisions, not answer strings (several answers are identical).

## Independent comparisons

Keep native, rewrite-only, graph-only, and iterative evidence-seeking separate. No router or ensemble. For iterative, use a current authorized seed to identify a missing field and issue at most one targeted lookup. No inferred answer or second follow-up. Require the complete source chain. For graph-only count adjacency reads against the same budget. For each arm cap at two logical retrievals, 10 candidates total before filtering, five returned sources, 150 ms wall time including final validation. Charge timeouts as misses, report separately even on negatives. Record p50/p95, call counts and candidates seen. Include index construction and bytes separately. Use identical snapshots and cold/warm settings.

## Blind evaluation

Author questions from intent IDs without memory text; freeze questions, corpus and labels by independent SHA256 before tuning. Use separate development data; keep related templates and entities in a single split. 100 paraphrases, 50 zero-overlap positives (document tokenizer and entity treatment), 50 negative controls. Report recall@5 per positive stratum and pooled, negative false returns / 50, abstention and latency. No scoring timeouts as correct abstentions. Multi-hop cases require every necessary source in the top five. Report stale, deleted, conflicting and foreign-scope adversarial checks separately; any unauthorized or invalid return fails the arm. Use synthetic or public data only; no production vectors. Derived indexes must invalidate on source revision and deletion; always validate against authority before returning evidence.
