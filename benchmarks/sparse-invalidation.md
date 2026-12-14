# Text-grounded sparse retrieval and derived-key invalidation

Exploratory, not a release gate. **Retrieval class: full-scan, not budget-compliant** — the
retrieval arms scan the whole corpus and exceed the protocol's read/candidate/latency budget by
construction, so they are not comparable to bounded arms. The invalidation half is a validation
test rather than a retrieval arm and is unaffected by that limit. Harness:
`benchmarks/bench_sparse_and_invalidation.py`.
Raw output: `benchmarks/sparse_invalidation_results.json`.

Corpus: this repository's public documentation — 984 passages from 73 files,
6,616-term vocabulary, 87 tokens per passage on average
(`corpus_sha256` prefix `9a8d6b13cb9f11fe`). No production memory vectors.

## Sparse vs dense on the same passages

| arm | recall@10 | bytes per memory |
|---|---:|---:|
| BM25 (term statistics) | 0.985 | postings ≈ 4 B/token, ~87 tokens ≈ 350 B |
| hashed dense 768-d | 1.000 | 3,072 B |

Top-10 overlap between the two arms is **0.3965**, i.e. they agree on about four of
ten results. They are not redundant; that overlap is the argument for keeping a
sparse arm rather than replacing it with a dense index.

Read this as an upper bound, not a semantic result: queries are built from a
passage's own highest-weight terms, so the test asks "can this arm find the
passage it was given the vocabulary for". It does not measure paraphrase recall
and must not be compared to the 0/24 unmatched-phrasing number.

## Derived-key invalidation

The derived tier is a build-time snapshot (token → memory id) and is never
updated. Mutations land only in the authority store, exactly as they would when a
background indexer lags. 400 cases per condition, 10,000 records, half of them in
a scope the caller cannot read.

| condition | cases | returned by derived tier | returned after authority validation |
|---|---:|---:|---:|
| deletion | 400 | 400 | **0** |
| supersession | 400 | 400 | **0** |
| expiry | 400 | 400 | **0** |
| revocation | 400 | 400 | **0** |

Acceptance (**zero stale or unauthorized returns across all four conditions**) is
met: 0 of 1,600.

The first row set is the point: a derived tier alone returns **every** mutated
memory as a valid hit. Nothing about the index makes it safe; only validation
against the authority — tombstone, expected revision, validity window, scope and
grant — does. That is the rule the protocol states, now measured rather than
asserted.

Method note: an earlier version of this fixture reported 107 "leaks" under
revocation. The defect was in the fixture, not the design — it rotated a record's
scope among three values, so a third of the "revoked" records landed back inside
the caller's own scope and were legitimately readable. The current fixture
withdraws a grant instead of rotating scope, which is what revocation actually
means.

## What this does not cover

- No latency column: the harness is a pure-Python scorer, so timings would not
  transfer. The protocol's 150 ms budget needs the real index.
- Single-process, single-threaded, no ANN structure.
- Deletion/supersession are authority-state checks; they do not exercise a real
  background indexer's lag or a partial write.
