# Scoped OpenSearch aggregate contract

`palimpsest.opensearch_aggregate.OpenSearchAggregate` is a standalone storage
foundation for parity slices such as capture receipts, candidates, review, and
audit. It does not call SQLite or modify `OpenSearchAuthority`.

## Setup and scope

Construct it with a `NativeOpenSearchVectorStore` targeting a **dedicated**
index, plus the same fixed `namespace` and `workspace` scope values used by the
OpenSearch authority. Call `initialize()` explicitly. The component validates
the strict mapping, concrete index, OpenSearch cluster identity, and pins the
cluster/index identity for the instance lifetime. Do not point it at the
memory-authority index.

## Public API

- `create(resource_id, payload, request_id=...)`: create a pending aggregate
  at revision 1. Exact request/payload replay returns the current aggregate,
  even after later revisions; reused IDs with different payloads conflict.
- `get(resource_id)`: authoritative, scoped read; missing or inaccessible
  aggregates fail closed.
- `update(resource_id, expected_revision=..., changes=..., request_id=...)`:
  merge payload changes at the exact current revision, advance one revision,
  and append one audit event. Reviewed aggregates cannot be changed.
- `review(resource_id, expected_revision=..., actor=..., request_id=...)`:
  atomically change `pending` to `reviewed`, advance one revision, and append
  exactly one audit event in the same OpenSearch document CAS.

`AggregateConflict` (a `WriteConflict`) means a stale revision, conflicting
idempotency replay, or a lost CAS race. Read the aggregate again before retry;
never silently retry a review with a changed revision. A same-request/same-body
replay is idempotent.

## Atomicity and limits

A single aggregate is one OpenSearch document. Create uses `/_create`; updates
use `if_seq_no` and `if_primary_term`; writes wait for active shards and refresh,
then require exact authoritative readback. The payload, current status/revision,
create receipt, and append-on-mutation audit events are committed together.
This gives atomicity within one aggregate only—not across multiple aggregates.
The request receipt namespace is aggregate-local. Audit append-only behavior is
maintained by this API's CAS mutations; callers must not bypass it with direct
index writes or grant unrestricted index-write access. The component is a
foundation, not a drop-in implementation of the SQLite Store/service API.
