# Evidence and limits

Start here when evaluating a claim about correctness, reliability, or
usefulness. A passing algebra test, a returned memory, and a completed agent
task are different observations.

## Acceptance levels

1. **Unit or algebra:** one operation behaves as asserted.
2. **Contract or integration:** a defined path respects scope, lifecycle, and
   transport contracts.
3. **Full suite:** the complete suite ran on an identified revision; skips and
   warnings remain visible.
4. **Deployment:** the installed process returns the intended identity,
   authorization, and recall behavior.
5. **Task outcome:** agents create independently checked artifacts under frozen
   conditions.

A lower level does not establish a higher one. Fixture results do not prove
live vendor, cold-server, boot, deletion, or deployment behavior. Check the
exact source revision and the current CI run before making release claims.

## Preserve useful distinctions

Every count belongs to a revision, fixture, and scope. Keep failed trials,
interrupted runs, skips, and resource warnings visible. A repaired follow-up
does not replace its failed baseline. Historical operator-run reports and
deployment measurements are not distributed with this public release.

An explicit capture that preserves literal punctuation still creates only a
pending candidate. Separate review is required before that evidence is eligible
for recall. Contract tests cover the bounded capture, review, citation, and
forget paths; they do not establish user benefit, semantic quality, or
deployment performance.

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
