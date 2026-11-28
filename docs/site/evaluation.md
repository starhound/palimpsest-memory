# Evaluation and performance

## What a test result means

Contract tests establish specific behaviors such as scope enforcement,
provenance, lifecycle, transport parity, and recovery refusal. They do not by
themselves establish broad semantic understanding or better agent task
completion. Check the exact source revision and its complete test result before
making a release claim.

Run deterministic contract checks with synthetic fixtures and disposable
stores:

```bash
python -m unittest discover -s tests -p 'test_*.py' -q
python scripts/evaluate.py
```

Report unavailable prerequisites, skipped tests, and warnings. Do not treat a
focused pass as a full-suite result. Keep test inputs synthetic; do not use
personal histories, live memories, production databases, or private provider
state for evaluation.

## Measure performance

Separate local Store/Service execution, embedding time, transport, credential
resolution, provider initialization, and complete client recall. Use fixed
synthetic fixtures, disposable copies, and a recorded revision and configuration.
Report the sample count, cold/warm policy, percentile method, errors, and failed
runs. Compare timings only when benchmark provenance and semantic outcomes are
compatible. Record the source revision, runtime, configuration, and fixture
identity with each local result.

A local synthetic result describes that run and environment; it does not
establish behavior on other hardware or in a deployed service. Performance
targets are not guarantees.

## Measure usefulness

Use paired memory/no-memory tasks with the same model, tools, context budget,
and acceptance criteria. Check whether cited evidence reaches the model request,
not just whether an API returned rows. Separate infrastructure failures from
wrong answers. Measure unsupported claims, stale/conflict handling, privacy,
task success, context cost, and latency. Human effort must be measured directly;
automated proxies do not establish time saved.

Synthetic task results are bounded observations, not proof of population-wide
benefit. Broader claims require consented and redacted tasks, independent
review, and separately verified deployment evidence. See [evidence and
limits](evidence.md).
