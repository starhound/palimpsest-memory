# Cognition receipts

A receipt is a content-free projection of an already-produced, opt-in cognition coordinator result. It is not hidden reasoning, a new retrieval, or a claim that an application delivered the evidence to a model.

The Python API is `palimpsest.domains.cognition.receipts.selection_receipt(source, selection, outcome, ...)`. Pass the exact selection emitted by the coordinator's source and its intact coordinator result. The result is accepted only when the coordinator-produced object is unmodified, the selection remains exactly authorized, every selected route revalidates, and every cited or ancillary reference still resolves at the exact current revision in that same trusted source scope. A revoked selection, unavailable authority, changed revision, malformed result, or out-of-scope reference returns `status: unavailable` and withdraws every receipt field.

The projection can include allowlisted route coverage, exact citation IDs and revisions, finite scores when the producer actually supplied them, and non-negative request budget counters supplied by the caller. It never copies evidence bodies, private status text, unknown route names, credentials, or hidden reasoning. Missing scores and counters remain unavailable; they are not rendered as zero. Temporal coverage is a named route when returned by the coordinator.

An optional refresh result is projected only after all of its refs pass the same exact current-authority check and its status is an allowlisted value. Inspection itself never refreshes, consolidates, adjudicates, or changes state. A consolidation receipt is `null` when no trusted producer supplied one; this helper does not manufacture a consolidation event. Consumers must keep this distinction between absent telemetry and a completed operation.

The receipt helper is an API building block. It is not currently wired to a UI or bridge endpoint, and its projection is not proof of prompt delivery. Callers should expose only the returned fields and keep the entire operation read-only.

Run the synthetic producer, refresh, revocation, and privacy regressions with:

```sh
PYTHONPATH="$PWD" python3 -B -m unittest \
  tests.test_cognition_receipts tests.test_cognition_orchestration
```
