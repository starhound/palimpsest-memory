# Mutable OpenSearch generation operator

`scripts/authority_generation.py` uses `scripts.authority_upgrade_backup.Cluster.call`
and `scripts.authority_rollover._read_all`; it talks to the real OpenSearch REST
API. It is manual operator tooling and is not invoked by split preparation,
startup, capacity monitoring, or background maintenance.

## Contract and sequence

1. Stage a distinct concrete successor, preserving each `_id` and complete
   `_source`. The old and new indices must be write-blocked. The sole, unfiltered,
   unrouted write alias must point to the pinned source concrete index.
2. `plan_mutable_generation` requires a separate authorization callback and an
   `operator_fence` context manager. It checks cluster UUID, both concrete index
   UUIDs, alias singleton identity, durable write blocks, then refreshes and
   scrolls all content from each concrete index. The existing rollover reconciler
   requests partial results off, requires exact timeout/shard-completeness fields
   on every page, checks unique IDs, confirms scroll cleanup, and independently
   reconciles the full count. It emits a digest over sorted `(ID, source-digest)`
   rows.
3. `activate_mutable_generation` requires a new explicit authorization. While
   the caller's operator fence remains held, it re-blocks writes, rechecks
   cluster/index identities and full current content against the plan, then
   sends one `_aliases` request removing the expected source alias and adding it
   to the successor as the sole write index. It verifies the binding, identities,
   and complete contents before unblocking the successor. The source remains
   retained and blocked. If the process stops after swap but before unblocking,
   writes fail closed and an operator must inspect state; no automatic recovery
   or reverse swap occurs.
4. Clients must be opened against the alias after activation. `OpenSearchAuthority`
   now resolves a write alias to exactly one concrete index, pins that concrete
   UUID, and validates every returned `_index` against it. Its existing document
   `_seq_no`/`_primary_term` CAS remains the mutation guard. The loopback test
   exercises read, correction CAS, stale revision refusal, forget tombstone, and
   rollback refusal after divergence through that alias with the same old ID.
5. `rollback_mutable_generation` is separately authorized. It blocks both
   generations, checks exact source and current target UUIDs, and requires both
   full ID/content digests still equal the original plan before atomically
   reversing the alias. Any post-activation divergence refuses rollback. It
   never copies changes, replays writes, or deletes either index.

## Operator fence and limits

OpenSearch alias updates are atomic cluster-state updates, but the API has no
compare-and-swap predicate over the alias's complete target set. The utility
therefore requires an exclusive operator fence that excludes every competing
alias administrator for the check/swap interval; `must_exist` on the remove
also makes a missing expected source fail. A process-local mutex is not such a
production fence. The real integration test uses it only because its owned
single-node fixture has one test process and no external administrator. Production
fencing, operator authentication, writer drain, service restart behavior, and
configuration propagation remain outside this code and are not proven here.

The operator cannot prove that a supplied callback is a real writer fence, that in-flight writes have drained, or that an operator is authenticated; these are external preconditions. It also cannot prove that its OpenSearch identity can see every document: complete reconciliation requires unrestricted visibility to the intended concrete index. Index-level write blocks cannot permit alias writes while denying direct concrete-index writes. After the verified swap, the successor must be unblocked for service, so deployment ACLs must restrict the writer to the alias and prevent direct concrete-index mutations. Those ACLs and production fencing are not exercised by the single-process loopback fixture.

This operator does not itself perform a split, migrate clients, or authenticate an
operator. It requires complete scroll responses and refresh permission. It can
leave both indices write-blocked on any uncertain transition, by design. The tests
use only isolated, synthetic, loopback OpenSearch data.

## Disposable integration test

`tests/test_authority_generation_opensearch.py` refuses non-loopback, credentialed,
or non-fixture endpoints and cleans only its unique `p26-*` concrete indices and
alias after rechecking the cluster UUID. It is opt-in:

```sh
PALIMPSEST_TEST_OPENSEARCH_URL=http://127.0.0.1:<fixture-port> \
  python -m unittest tests.test_authority_generation_opensearch -v
```

A skipped default test is not OpenSearch acceptance evidence.
