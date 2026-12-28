# Issue #70: frozen failed independent result

This report preserves the one-shot public handoff already recorded on issue #70. It does not re-run the independent fixture, infer per-class values, or claim qualification.

- Candidate revision: `77cf5659b69e3fd3f513f5a7ea197a569bc12de8`
- Public sync: #87 at `94c99956da288abdeb83be3657ab334aec97e833`; the issue handoff states the candidate, scorer, and protocol files were identical.
- Frozen manifest SHA-256: `836d54b8f0dffbeac9cecbae4271a397ed0ef1e84be8697784d2c5db40000ec8`
- Run: one seven-case synthetic independent Native evaluation; no repeat or tuning.
- Result: **not qualified**. Recall@5 was 60% cold and 60% warm, below the 85% minimum. Cold p95 was 32.77 ms; warm p95 was 28.91 ms. The handoff reported zero negative false returns, stale returns, unauthorized returns, and unavailable cases.
- Scope: no OpenSearch or production inference. Retrieval remains opt-in; this failed result does not authorize activation.

## Metric availability in the frozen handoff

The public aggregate handoff does not contain per-class rows or top-1. Those values cannot be reconstructed from the published aggregates, and this checkout does not contain the original independent fixture or score rows. They are recorded as **not reported / unrecoverable from retained evidence**, not as zero or as a new measurement.

The current public scorer emits `overall`, `by_class`, and `by_backend` objects. Each class aggregate includes recall@5, top-1 accuracy, negative false returns, abstention precision, p95 latency, stale returns, and unauthorized returns (with case and answerable counts). These public development-fixture capabilities do not backfill the frozen independent run.

## Verification boundary

Only the public synthetic development fixture may be exercised for this change. The original independent result is preserved as-is; no sealed fixture access, blind rerun, holdout inspection, tuning, or activation is part of this report.
