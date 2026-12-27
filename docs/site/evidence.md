# Evidence and limits

<div class="pm-lead">Before making a claim, identify what was actually observed and at which boundary: a test, an installed deployment, or a user task.</div>

Use the [engine inventory](development.md#engine-facet-inventory) to locate implementation evidence and known gaps. Use [evaluation](evaluation.md) to plan a usefulness comparison. Neither a passing test nor returned rows establish successful task completion.

## Acceptance levels

1. **Unit or algebra:** one operation behaves as asserted.
2. **Contract or integration:** a defined path respects scope, lifecycle, and
   transport contracts.
3. **Suite or CI run:** the selected tests ran on an identified revision; record what was collected, skipped, failed or not run.
4. **Deployment:** the actual installed process passes identity, authorization and behavior readback in the intended environment.
5. **Task outcome:** independently graded artifacts demonstrate what agents did under frozen conditions, against a stated baseline.

These are different evidence scopes, not interchangeable badges. A disposable recovery pass is not physical erasure or live-vendor compatibility. Hosted CI, deployment and task benefit each need their own evidence. Check the exact source revision and the relevant job or artifact before making release claims.

## Preserve useful distinctions

Use **observed** for a real run with recorded inputs, **source-backed** for code or workflow inspection without a matching run, **historical** for observations tied to an older revision, and **not measured** for missing outcomes. Keep failed trials, interruptions, skips and resource warnings visible. A repaired follow-up does not replace its failed baseline. The [historical acceptance summary](feature-acceptance.md) is not a current release receipt. Private operator-run evidence and deployment measurements are not distributed here.

An explicit capture that preserves literal punctuation still creates only a
pending candidate. Separate review is required before that evidence is eligible
for recall. Contract tests cover the bounded capture, review, citation, and
forget paths; they do not establish user benefit, semantic quality, or
deployment performance.

### Citations and receipts

- A retrieval citation points to source evidence. Check scope, source identity, content hash or repository revision, the cited span, and whether the source still supports the claim. A returned citation is not proof that the final prompt contained it, that the model used it, or that the answer was correct.
- An operation receipt describes that operation's outcome. A pending capture is not approval, a retention preview is not deletion, and a completed logical forget is not physical erasure. Use the corresponding authorized readback and record exclusions, deferred work or failures rather than assuming completion.
- A test or build receipt links the exact source/tree and dirty status to the command, runtime, fixture version/digest, output, exit status, skips and warnings. For hosted CI include the public run/job and attempt; for release artifacts also check digest and provenance. A digest identifies bytes; it does not authenticate the producer by itself.

Publish only synthetic or consented, redacted evidence. Keep credentials, private refs, raw memory, internal logs, runner identities and infrastructure out of public receipts. When no shareable result exists, mark the claim unverified rather than inventing a receipt.

## Reproduce contract checks

```bash
PYTHONPATH=. python -m unittest tests.test_bsc_literal_capture -v
PYTHONPATH=. python -m unittest tests.test_discovery_runner -v
```

Focused tests establish only their asserted behavior. Run and inspect the full
suite separately. Do not turn a focused pass into a release or deployment claim.

## Evaluate usefulness

Use paired memory/no-memory tasks with the same model, tools, context budget,
and acceptance criteria. Check whether cited evidence reaches the model request,
not only whether an API returned rows. Separate infrastructure failures from
wrong answers. Measure unsupported claims, stale/conflict handling, privacy,
task success, context cost, and latency. Measure human effort directly; automated
proxies do not establish time saved.

Use consented, redacted tasks and disposable stores. A small synthetic study can
inform a larger study, but does not establish population-wide benefit or justify
a production default. See [evaluation methods](evaluation.md).
