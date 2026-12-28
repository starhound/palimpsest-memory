# Cognition receipts

A receipt is a content-free projection of an already-produced, opt-in cognition coordinator result. It is not hidden reasoning, a new retrieval, or a claim that an application delivered the evidence to a model.

The Python API is `palimpsest.domains.cognition.receipts.selection_receipt(source, selection, outcome, ...)`. Pass the exact selection emitted by the coordinator's source and its intact coordinator result. The result is accepted only when the coordinator-produced object is unmodified, the selection remains exactly authorized, every selected route revalidates, and every cited or ancillary reference still resolves at the exact current revision in that same trusted source scope. A revoked selection, unavailable authority, changed revision, malformed result, or out-of-scope reference returns `status: unavailable` and withdraws every receipt field.

The projection includes allowlisted route coverage, exact citation IDs and revisions, finite scores when the producer actually supplied them, and the coordinator-bound budget limits plus candidates/bytes consumed. Caller-supplied budget values are ignored; missing scores remain unavailable, not zero. It never copies evidence bodies, private status text, unknown route names, credentials, or hidden reasoning. Temporal coverage is a named route when returned by the coordinator.

An optional refresh result is projected only after its refs are members of the producer-authorized selection/evidence set and pass the same exact current-authority check; an ancillary caller cannot use it to probe an unrelated ID. Inspection itself never refreshes, consolidates, adjudicates, or changes state. A consolidation receipt is `null` when no trusted producer supplied one; this helper does not manufacture a consolidation event. Consumers must keep this distinction between absent telemetry and a completed operation.

The receipt helper is an API building block. It is not currently wired to a UI or bridge endpoint, and its projection is not proof of prompt delivery. Callers should expose only the returned fields and keep the entire operation read-only.

Run the synthetic producer, refresh, revocation, and privacy regressions with:

```sh
PYTHONPATH="$PWD" python3 -B -m unittest \
  tests.test_cognition_receipts tests.test_cognition_orchestration
```
