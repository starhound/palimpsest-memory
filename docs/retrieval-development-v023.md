# Retrieval baselines for 0.23 development

**No-go for qualification.** Against the released 0.22.0 engine, default Native
selection found complete evidence for 4 of 15 answerable questions. Opt-in
fusion found 11 of 15 (73.3%). Neither reached 85%. Both returned nothing on
all six negatives. No defaults changed. These public Native examples are not blind
results or a comparison with a prior private corpus. The OpenSearch default
was measured separately below.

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

## Native 0.22.0 results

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

## OpenSearch 3.9.0: released default only

The published 0.22.0 wheel exposes `Authority.select`, but not an OpenSearch
fused selector. The latter is **unsupported**, not a zero and not a Native
result. This separate diagnostic does not participate in the paired Native
gate or in independent qualification.

Use the [disposable-node procedure](opensearch-parity-64-79.md#reproduction-and-verification)
with a fresh `disposable-scale64-node` and its verified cluster UUID. Never
point this at a persistent service. The runner creates and removes two
randomly named indices. Confirm no `palimpsest-quality-` indices remain and
stop the node after the run. For the release baseline, install the verified
wheel offline into a new private target (`$TARGET`). The source checkout
supplies the evaluation harness, not the engine. With Python 3.11 or later,
the CI dependencies and the pinned local encoder, run from the checkout:

```sh
python -I -m pip --isolated install --no-deps --no-index --target "$TARGET" "$WHEEL"
PYTHONPATH="$TARGET:$PWD" python -PB -m evaluation.opensearch_default_v023 \
  --wheel "$WHEEL" --port "$PORT" --cluster-uuid "$CLUSTER_UUID" > opensearch-default.json
```

The runner checks the pinned 0.22.0 wheel, its `RECORD`, the installed files
and the origins of the loaded modules before and after the replay. The MCP
adapter must come from the release; the benchmark bridge comes from the
checkout. `-P` keeps Python from putting the current directory first. A
checkout engine or a mixed installation is not valid baseline evidence.
Exit 2 with a complete report denotes a failed development check. An
exception or missing report is not an abstention or a quality result.

For the offline install and refusal tests, set `PALIMPSEST_RELEASED_WHEELS`
to the parent of `v0.22.0/` containing the wheel, then run
`python -B -m unittest tests.test_opensearch_default_v023` from the checkout
without the target on `PYTHONPATH`. Without that variable the installed-wheel
test is skipped. The report contains local paths; share only redacted results.

The authority writes each fixture record with its original validity time.
Three inaccessible records use a separate workspace and index with a positive
readback there. This checks isolation across workspaces, **not** private
ownership within one workspace. The pinned MiniLM encoder supplies normalized
384-dimensional vectors, not the scale test's two-dimensional fixture.
Timing includes the in-process MCP bridge, actual OpenSearch requests and
exact revalidation of nonempty selections. Even an empty selection must
match the query, scope, budget, filters and digest. Invalid envelopes and
failed revalidation abort the run. First and repeat mean consecutive requests on a ready node; the first
request is not a cold startup. An untimed third call observes records entering
`_select_candidates` only for attribution, not scoring.

The released default returned complete answers on **4/15** positives and no
hits on **6/6** negatives in both passes. None of the eleven misses had a
complete candidate pool at the selection boundary. This observation does
not say which earlier search step lost a record. No stale, unauthorized or
unavailable results occurred. Recall and p95 both missed their targets.

| Class | Correct / cases | First / repeat p95 (ms) |
| --- | ---: | ---: |
| `exact_identifier` | 3/3 | 248.06 / 179.78 |
| `entity` | 1/3 | 163.53 / 158.68 |
| `paraphrase` | 0/3 | 70.33 / 67.99 |
| `temporal` | 0/3 | 104.06 / 66.15 |
| `multi_hop` | 0/3 | 160.61 / 160.26 |
| `negative_missing` | 3/3 | 68.31 / 66.12 |
| `negative_ineligible` | 3/3 | 63.99 / 64.32 |

Correct means the full answer in the first five results or an empty result
on a negative. The table shows the CLI run. The isolated API run and the
CLI run used distinct disposable nodes. They agreed on all 42 ordered
decisions and discovery classifications. First / repeat p95 was
193.16 / 169.11 ms and 191.37 / 168.48 ms, respectively. Model setup took
278.91 and 384.81 ms outside the request clock. Both runs used Linux
x86-64, Python 3.14.9, ONNX Runtime 1.32.0 and OpenSearch 3.9.0 with a
768 MiB heap, two JVM processors and no index replicas. Both removed their
test indices and stopped their nodes.

Two [earlier development runs](https://github.com/starhound/palimpsest-memory/issues/104#issuecomment-8292437128)
used external artifact checks and did not validate empty responses in the
runner. Their results are retained separately, not pooled with these runs.

```text
wheel_sha256 493a1b27c52cd3d1c3314c8516824cdf087a13def878aacf70da8a051b4227b9
runtime_sha256 73067e05aa14370ec259acbf6077ec03f845564e7b0eb4a323ddd0728e859a1e
runner_sha256 2365674e4118a9f3a4354b25a0d2f91620fcab1243c314a652b8b63b504bbb6e
adapter_sha256 08e403d66596a817a57ff8bcc4838e49c29ec681c7a8b47eab691e73b338a6e7
bridge_sha256 cad0a8aeca25a3e58e91e8a68766c3404cb4c4ab3102d2c122535a0915893d28
fixture_sha256 58888cec545c736123c8af4822731bb6d267cdb5c151d48adc79ecc72b158dc8
```

## Changing project states: Native fusion only

The published 0.22.0 wheel and the engine built from `b0b55c7` both returned
all 39 expected evidence sets on this separate public fixture. **No quality
gain on these cases.** The original default/fused gate still fails. This
exercise does not measure default selection, OpenSearch, answer generation
or a blind holdout. It does not change the original fixture or its scores.

Each of three projects has two dated states and a similarly named Annex.
The dates are metadata, not text in the records. Reversing insertion order
kept each as-of answer unchanged. Swapping the two timestamps changed all
three as-of answers. The change questions required both records, not just
one hit. Each run also checked 11 answerable cases in total and two negative
controls (missing information and private evidence). Neither wheel returned
stale or unauthorized evidence or a result on a negative.

| Installed engine | Setup ms | Forward p95 ms | Reverse insertion p95 ms | Swapped dates p95 ms |
| --- | ---: | ---: | ---: | ---: |
| Published 0.22.0 | 289.42 | 32.89 | 33.41 | 33.59 |
| Local `b0b55c7` | 293.25 | 33.87 | 30.17 | 31.43 |

Each timing covers one pass over 13 cases at limit five, including a fresh
revision and content read when results exist. These are not cold/warm
pairs. Setup includes the first encoder call. Small timing differences here
are not evidence of a speedup.

Run from the repository root with the pinned model in the Native default
location. If `COG_TOKEN_MODEL_DIR` is set, it must resolve to that same
directory. A mismatched path can cause Native to reload the encoder inside
the timed call. Missing model files or an unavailable response invalidate
the run. A completed, failed development gate exits 2.

```sh
python -B -m unittest tests.test_retrieval_changes_v023
python -B -m evaluation.retrieval_changes_v023 > paired-state-report.json
```

For the installed comparison, each interpreter used an isolated wheel and
the same evaluator, scorer, protocol and seed helper. The harness linked
its `palimpsest` directory to that installation for source hashing. All
286 installed Python files matched each wheel and all 222 engine modules
matched their Git blobs. The local build still has 0.22.0 metadata. Use
the engine and wheel digests, not the version string, to tell them apart.

```text
runner_sha256 f8d71a227597fb341370d354140104a814c3c2ea5840be7c21462fc0b7f281a7
fixture_sha256 08b01ecdf15607c80a2dc83eb7bcfcfb46cf0d9f4fdfc1d1d3b87deeb63b2480
scorer_sha256 dcf01c88cb4413880deb5bab98cdcba7784f85d086f7d48c79434bdad10430c0
published_commit 41c8dac609e5595e7a925866b5ef1394d04ae9f4
published_wheel_sha256 493a1b27c52cd3d1c3314c8516824cdf087a13def878aacf70da8a051b4227b9
published_engine_and_seed_sha256 e54f6568ee98a70756eae66193bf37b26c1d21f659e7088ba944765f76107300
candidate_commit b0b55c7736131621d1447f2d0648fc3ff216ee37
candidate_wheel_sha256 b234eb9a173daa2f2dfffc51d4499a36bd2239d403b4586b4bc597483e195113
candidate_engine_and_seed_sha256 87021538804dbe684883992bbe8df96d5f98e8a1eafab3030824292c280115cb
```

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
