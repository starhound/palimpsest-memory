# Evaluation and performance

See [memory quality gates](memory-quality.md) for sample counts and recovery drills. Run `PALIMPSEST_HERMES_SOURCE=/path/to/hermes-agent python -m benchmarks.bench_hermes_recall` from source for synthetic recall regressions. Report exploratory misses separately. This fixture is not an OpenSearch latency test or held-out quality estimate.

## What a test result means

Pick the input, comparison and observable result before running a study. The same engine can pass a provenance test, tie a retrieval baseline and still have unknown user benefit. Use the [acceptance boundaries](evidence.md#acceptance-levels) when reporting results.

Run from the repository root in an isolated shell with disposable stores and no live provider or backend configuration. Use the [test dependencies](development.md#contributing) for the MCP citation fixture. These commands use checked-in fixtures, not a live model.

```bash
git status --short
git rev-parse HEAD
unset REMOTE_GPU_EMBEDDING_URL PALIMPSEST_EMBEDDING_ENABLED PALIMPSEST_NATIVE_VECTOR_BACKEND
PYTHONPATH=. python scripts/evaluate.py
PYTHONPATH=. python scripts/benchmark_bsc_ablation.py
PYTHONPATH=. python scripts/evaluate_usefulness.py
PYTHONPATH=. python -m evaluation.matched_vector
PYTHONPATH=. python -m evaluation.matched_vector --provider-mode outage
PYTHONPATH=. python -m evaluation.code_rename_citation_accuracy
```

Inspect each JSON report, not just its exit code. In particular `scripts/evaluate.py` and `scripts/evaluate_usefulness.py` print `passed` without converting it to a failure exit code. Neither `--commit` nor a reported HEAD proves a clean checkout. Run [preflight and discovery](development.md#full-suite-preflight) separately for suite-level evidence.

### What the synthetic fixtures measure

| Fixture and evidence path | Baseline and observable result | What it does not measure |
| --- | --- | --- |
| `evaluation/manifest.json`, v1.1.0; `palimpsest/evaluation.py` | Eight contract checks, including literal recall, correction interval boundaries, scope/privacy and abstention. Synthetic seed provenance is explicitly admitted; the correction must bind its own provenance. The item called `code_evidence_grounding` is a field-name check only; use the code-rename fixture for actual citation assertions. | Comparative retrieval, repository grounding quality, model or human outcomes. |
| `evaluation/corpora/bsc_ablation_v1.json`; `evaluation/bsc_ablation.py` | Seven authored records, eight queries (two negatives); both arms use the same admitted candidate pool and lexical/entity/rehearsal weights. The control zeros only the BSC contribution; the other arm exercises native BSC. Compare rank, irrelevant returns, safety controls and candidate mismatches. | A keyword-only versus semantic-vector study, a production toggle, broad semantics, transport/tail latency or task gain. |
| `evaluation/conversational_corpus.json`; `palimpsest/usefulness_evaluation.py` | Deterministic extractive comparison with and without memory: eight cases, sixteen rows, with separate relevance/correctness proxies and explicit feedback status. | A live Hermes conversation, an LLM grading run, human feedback or time saved. An `unknown` feedback metric is not 0% usefulness. |
| `evaluation/matched_vector_v1.json`; `evaluation/matched_vector.py` | Six matched queries compare deterministic ordering against numeric vector reranking of the same candidates. The outage command deliberately fails the fixture provider and checks fallback. | Semantic embedding uplift, provider reliability or the performance of corpus-wide vector candidate discovery. |
| `evaluation/fixtures/code_rename_citation_history_v1.json`; `evaluation/code_rename_citation_accuracy.py` | Three synthetic Git revisions exercise CLI, loopback HTTP and MCP with the installed `mcp` extra. Check path, span, symbol, content hash and revision against the fixture; check stale responses separately. | Real-world repository citation accuracy, factual correctness of answers or coding task gain. |

### Observed on the public base

Local runs from clean public base `14668237d17816b075e2706474c03493dffbe968` on Python 3.14.4. Each command exited 0. Inspect the named report fields when reproducing:

| Output | Observed result |
| --- | --- |
| Deterministic evaluation (`checks`, `failures`) | 8/8 checks reported passing, including the field-name-only check. |
| BSC ablation (`cases`, `candidate_mismatches`, `negative_returned`, `safety_violations`) | One query improved in reciprocal rank (0.5 → 1.0); seven tied. No candidate mismatches, negative-query returns or fixture safety violations. The report sets both `semantic_gain_measured` and `model_usefulness_measured` to `false`. |
| Extractive comparison (`metrics`, `metric_separation`) | Both arms had relevance proxy 3/8 and correctness proxy 2/8; both abstained in all eight cases and consumed no context. Explicit user usefulness was `unknown`; no improvement was observed on these proxies. |
| Matched vectors (`provider_failures`, `no_signal`) | Numeric arm: 0/6 provider failures and 1/6 no-positive-signal cases. Outage control: 6/6 provider failures and no measured no-signal rate. Semantic uplift and user usefulness were both `null`. |
| Code rename citations (`summary`) | 9/9 fresh citations matched the expected fixture evidence and 6/6 stale responses withheld evidence. The report makes no factual correctness claim. |

The runners report fixture SHA-256 identifiers and the BSC runner also reports source fingerprints and dirty status. Use those fields to compare reruns, not to infer hosted, deployed or user-facing results. No live-model, installed-provider or human study was run for this receipt.

### Keep retrieval lanes separate

- Use explicit lexical retrieval as a literal baseline, not as a description of hybrid. For a reranking comparison hold admission, candidates, output budget and query information fixed; candidate discovery is a separate experiment. SQLite's default hybrid scores admitted lexical/conditional-entity candidates using native BSC, BM25 and entity signals with bounded rehearsal. Its optional dense path reranks those candidates. Experimental OpenSearch authority discovers lexical, k-NN and conditional entity candidates and fuses lexical, cosine, BSC and entity evidence; do not transfer a SQLite result to it. Run dense comparisons only with a declared provider/model, dimensions, corpus and configuration; report degraded or missing lanes instead of folding them into a successful dense run.
- Keep authored vector fixtures (`evaluation/matched_vector_v1.json`) separate from provider-driven protocols and from a deployed embedding benchmark. A ranking pass on synthetic vectors does not establish paraphrase quality, multilingual transfer or live provider behavior.
- Reviewed literal role and episode recall are explicit read paths with scoped source citations, not generalized prose extraction or a completeness guarantee. Experimental `bsc_query_association` and `bsc_query_sequence` are separate projection reads, not substitutes for reviewed recall or a default retrieval lane. Persistent projections and native handoff freshness checks require their own opt-in configuration and evidence. See [techniques](engine-techniques.md) and [native client boundaries](agents.md).

## Measure performance

Separate local Store/Service execution, embedding time, transport, credential
resolution, provider initialization, and complete client recall. Use fixed
synthetic fixtures, disposable copies, and a recorded revision and configuration.
Report the sample count, cold/warm policy, percentile method, errors, and failed
runs. Compare timings only when benchmark provenance and semantic outcomes are
compatible. Record the source revision, runtime, configuration, and fixture
identity with each local result.

A local synthetic result describes that run and environment; it does not establish behavior on other hardware or in a deployed service. The BSC ablation runs baseline first and records one direct-Store timing per arm/query, not a latency distribution or speedup. For reusable timing evidence, balance arm order and report startup, fallback, refusals, throughput and sample counts separately. Performance targets are not guarantees.

## Measure usefulness

Use paired memory/no-memory tasks with the same model revision, tools, context budget, acceptance criteria and search access. Fix the task corpus before the run, vary arm order, and grade the resulting artifacts independently where possible. Check whether admitted citations reach the model request, not just whether an API returned rows; grade citation support separately from task completion. Keep retrieval judgments, task grades and explicit user feedback in separate denominators. Separate infrastructure failures from wrong answers. Include unsupported claims, stale/conflict handling, privacy, task success, context cost, and latency. Measure human effort directly; automated proxies do not establish time saved.

Synthetic task results are bounded observations, not proof of population-wide
benefit. Broader claims require consented and redacted tasks, independent
review, and separately verified deployment evidence. See [evidence and
limits](evidence.md).
