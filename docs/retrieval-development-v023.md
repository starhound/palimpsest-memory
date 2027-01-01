# Native retrieval baseline for 0.23 development

**No-go for qualification.** Against the released 0.22.0 engine, default Native
selection found complete evidence for 4 of 15 answerable questions. Opt-in
fusion found 11 of 15 (73.3%). Neither reached 85%. Both returned nothing on
all six negatives. No defaults changed. These public examples are not blind
results, OpenSearch measurements, or a comparison with a prior private corpus.

## Reproduce

Use a source checkout containing this runner, the repository's pinned model
and tokenizer already installed in the [local model directory](cog_token.md),
and the test dependencies from the CI lock. Run from the repository root:

```sh
python -B -m unittest tests.test_retrieval_development_v023
python -B -m evaluation.retrieval_development_v023 > native-report.json
```

A complete report with a failed development gate exits **2**. An exception
or absent model is a setup or protocol failure, not a quality measurement.
The runner never downloads a model. For the baseline, check that the engine,
seed helper and scoring code match `v0.22.0` (`41c8dac609e5595e7a925866b5ef1394d04ae9f4`):

```sh
git diff --exit-code v0.22.0 -- palimpsest/ tests/retention_fixtures.py evaluation/retrieval_acceptance_v022.py evaluation/independent_offline_v022.py
```

For a candidate, keep the public inputs and budget fixed, record the new
engine digest, and compare the same case IDs, not just totals. The runner
checks the fixture bytes before seeding and again while scoring. To exercise a
broken input, drop one observation from the generated report:

```sh
python -c 'import json; from evaluation.retrieval_development_v023 import score; score(json.load(open("native-report.json"))["observations"][:-1])'
```

This raised `ValueError: incomplete case/backend/temperature coverage`.
The tests also reject an omitted arm, a duplicate row, a missing class and an
incomplete expected chain. A partial returned chain is a miss, not invalid
input. A readable distractor on a negative is a false return even if access
was legitimate. An unavailable read never counts as a correct abstention.

## Measurement

Each arm and query gets a newly seeded SQLite database: 26 fictional records,
including three owned by another actor. The fixture stores event times,
visibility, queries and all expected evidence IDs. Both arms have the same
corpus, five-result limit and 2,048-byte evidence budget. Even the five
longest records together fit. The corpus fits inside both candidate limits;
this does not make the internal algorithms or work performed identical.

- `default`: `Native.select` with the normal selection policy.
- `fused`: `Native.fused_candidates` with all five lanes and `abstain=True`.
- Cold means the first query on a fresh store, not a cold OS cache. Warm
  means its immediate repeat. Both include a final authenticated snapshot
  check of returned revisions. Encoder initialization is separate and the
  same verified instance is reused. Seeding and diagnostics are untimed.
- A third call on answerable cases records IDs entering final selection
  (`_select_candidates`) or fused support checks (`structured_candidates`).
  This is the boundary between discovery and admission in this report. It
  does not resolve individual steps inside `Store.search`. Missing or
  inconsistent traces, including bypasses for calendar-only queries, stay
  unattributed. No score is taken from the instrumented call.

## 0.22.0 results

Python 3.14.9, SQLite 3.53.1. Encoder: `onnx-minilm-l6-v2|rev=1110a243fdf4|model=6fd5d72fe4589f18|tok=be50c3628f2bf5bb|dim=384|max=128|ort=1.32.0`.
Setup took 282.92 ms. Cold and warm returned the same ordered fixture IDs
and availability decisions. No stale or unauthorized returns or unavailable
cases were observed. All four fused misses (`paraphrase-2`, `paraphrase-3`,
`entity-3`, `multi_hop-3`) had the required records in the candidate pool but
not in the answer. All eleven default misses lacked complete evidence at the
selection boundary.

Recall requires all links in a chain in the first five results; top-1 credits
any required link in first position. False returns count negative questions,
not individual hits. Precision is correct abstentions divided by all
abstentions. A dash indicates a zero denominator. Timing is nearest-rank p95;
three cases per class describe these examples, not production tail latency.

| Native arm | Class | Recall@5 | Top-1 | False returns | Abstention precision | Cold / warm p95 ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| default | overall | 4/15 | 5/15 | 0/6 | 6/16 | 3.60 / 3.44 |
| default | entity | 1/3 | 1/3 | — | 0/2 | 3.53 / 3.44 |
| default | exact identifier | 3/3 | 3/3 | — | — | 3.61 / 3.36 |
| default | multi hop | 0/3 | 1/3 | — | 0/2 | 3.60 / 3.60 |
| default | negative ineligible | — | — | 0/3 | 3/3 | 1.98 / 1.89 |
| default | negative missing | — | — | 0/3 | 3/3 | 1.97 / 1.85 |
| default | paraphrase | 0/3 | 0/3 | — | 0/3 | 1.93 / 1.92 |
| default | temporal | 0/3 | 0/3 | — | 0/3 | 1.97 / 1.76 |
| fused | overall | 11/15 | 11/15 | 0/6 | 6/10 | 43.35 / 39.34 |
| fused | entity | 2/3 | 2/3 | — | 0/1 | 41.21 / 38.84 |
| fused | exact identifier | 3/3 | 3/3 | — | — | 47.20 / 38.51 |
| fused | multi hop | 2/3 | 2/3 | — | 0/1 | 43.35 / 40.12 |
| fused | negative ineligible | — | — | 0/3 | 3/3 | 36.34 / 36.86 |
| fused | negative missing | — | — | 0/3 | 3/3 | 37.36 / 35.64 |
| fused | paraphrase | 1/3 | 1/3 | — | 0/2 | 41.13 / 39.34 |
| fused | temporal | 3/3 | 3/3 | — | — | 39.71 / 37.95 |

### Input identities (SHA-256)

```text
binding_helper_sha256 2ed2caa41b6033d8f2d25c3f5712f0da5859a19b0d3c5a19729595407798730d
engine_and_seed_sha256 e54f6568ee98a70756eae66193bf37b26c1d21f659e7088ba944765f76107300
fixture_sha256 58888cec545c736123c8af4822731bb6d267cdb5c151d48adc79ecc72b158dc8
model_sha256 6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452
runner_sha256 a7bca31ff36ac5cf07b81a7a59a7fb5e54178ab049a5d8f6b9efc4cfe9dcc5e1
scorer_sha256 dcf01c88cb4413880deb5bab98cdcba7784f85d086f7d48c79434bdad10430c0
thresholds_sha256 e6e08bf6bf4f95782c853225f31612f658f4c9490ca700f491ceecf4321879da
tokenizer_sha256 be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037
```

The engine digest covers the Python engine tree and synthetic seed helper.
The scorer digest covers the reused 0.22 metrics. The runner digest also
binds the matrix rules: each arm and temperature must independently meet
recall ≥85%, p95 <150 ms, complete chains, zero negative hits, zero stale or
unauthorized returns and no outages. Any cold/warm decision disagreement
blocks the joint development pass. There is no OpenSearch fusion entry point
in this baseline. A Native run cannot qualify another backend.

## Independent operator handoff

Do not send this fixture for blind scoring. After passing development gates,
the independent operator must freeze fresh cases outside the implementation
team, verify the exact candidate and runtime, and bind the corpus, protocol,
scorer, thresholds, encoder and this public development fixture separately.
Follow the [custody requirements](retrieval-acceptance-v022.md) but do not
substitute a 0.22 development digest for the 0.23 digest. A versioned
independent scorer and manifest matching these inputs are still required.
Run cold and warm once per qualifying backend and retain all outcomes. Return
only per-class aggregates, counts, provenance and the verdict. A failed run
stays failed; never reuse that holdout for tuning or a rerun.
