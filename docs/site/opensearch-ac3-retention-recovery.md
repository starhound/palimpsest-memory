# Revision retention, document recall and staged sidecar recovery

This page documents three explicit native authority contracts. None of them
adds a SQLite fallback, a production store change, or a cross-index transaction.

## Revision-scoped retention

`set_retention` remains the record-wide compatibility contract. The
revision-scoped contract is separate:

```python
authority.set_revision_retention(
    memory_id, revision=2, expires_at='2026-02-05T00:00:00Z',
    policy='delete', expected_revision=4)
preview = authority.revision_retention_preview('2026-02-06T00:00:00Z')
authority.revision_retention_execute(
    preview['now'], preview['policy_version'], preview['preview_hash'],
    confirmed=True, request_id='retention-2026-02-06')
```

- A correction is a new revision with **no inherited deadline or policy**
  unless the caller supplies `expires_at` and `retention_policy` to
  `correct()` for that revision.
- `suppress` keeps the payload and read-time-excludes only that revision from
  current and temporal recall. `delete` removes that revision's content and
  vectors while retaining its SHA-256, correction events, revision numbers and
  minimal lineage so the chain still verifies.
- Deleting the current tip changes the record state to `revision_deleted`.
  Earlier revisions remain temporally recallable.
- A purge that would leave the retained chain unverifiable is refused before
  any write. Preview/execute are bounded and content-free; replay with the same
  request id and plan is a no-op, and a partial run resumes from the persisted
  per-revision request token.

## SQLite-global document recall

Native memory documents stay owner-scoped by default. Exact SQLite workspace
parity is an explicit, default-off compatibility mode:

```python
docs = OpenSearchMemoryDocuments(
    documents_backend, namespace, workspace,
    recall_authority=authority, compatibility_mode='sqlite-global-v1')
```

The mode requires a separately initialized authority with the same namespace
and workspace and a different concrete index. When enabled, `MEMORY.md` and
`USER.md` paragraphs are written as ordinary workspace-global recall entries
with `source=document:<name>`. A new snapshot creates/replays current entries
and then withdraws entries that disappeared. An empty snapshot withdraws every
entry for that document. The document revision advances only after recall
reconciliation succeeds, so a failed reconciliation is retryable with the same
`expected_revision`. Default mode continues to keep these entries out of
ordinary recall; there is no silent exposure.

## Staged sidecar recovery

`palimpsest.opensearch_sidecar_recovery` implements an explicit cutover for
authority, receipts, credentials, audit, BSC and documents. It is **not** a
blind cross-index restore and is **not** atomic across indexes.

```python
approved = plan(fence=fence, source=source_identities, target=target_identities,
                manifest=manifest, adapters=adapters)
result = apply(approved, fence=fence, source=source_identities,
               target=target_identities, adapters=adapters)
# On an incomplete run:
resumed = resume(approved, fence=fence, source=source_identities,
                 target=target_identities, adapters=adapters,
                 receipt=error.receipt)
```

Prerequisites:

- Exact source and target `(cluster_uuid, index_uuid)` pairs for every sidecar,
  all distinct between source and target.
- A bounded, digest-bound manifest of recovered rows. The manifest does not
  authorize any row outside it.
- An explicit writer fence checked before every stage.
- Sidecar-specific adapters: read-only credential and audit inventories, BSC
  row/rebuild/readback functions, document resync/readback functions, and the
  attribution receipt `plan`/`apply`/`readback` contract.

Stages, in order:

1. **Credentials** — validate source principals, workspace and roles, refuse a
   conflicting target registry, then provision new target-bound tokens. Source
   tokens are never reused; raw tokens are returned once in the operator result.
2. **Audit genesis** — verify the read-only source chain, then append one target
   `recovery_genesis` event whose details bind the source manifest digest,
   event count and head id.
3. **BSC** — rebuild from the exact authoritative recovered rows and require
   identical rebuild/readback receipts.
4. **Documents** — resync from the verified connector and require identical
   resync/readback receipts.
5. **Receipts** — use the explicit attribution receipt migration.

Credentials and source audit archives stay read-only. Every write is followed
by exact readback. A lost fence or failed stage returns
`SidecarRecoveryIncomplete` with a resumable receipt; confirmed stages are not
repeated. If any prerequisite or reconciliation step is unavailable, writable
recovery is refused before the first target write.

## Verification

```bash
PYTHONPATH=. python -m unittest \
  tests.test_opensearch_revision_retention \
  tests.test_opensearch_document_recall \
  tests.test_opensearch_sidecar_recovery -v
```

Live tests require an explicit disposable loopback OpenSearch node:

```bash
PALIMPSEST_TEST_OPENSEARCH_PORT=19273 PYTHONPATH=. python -m unittest \
  tests.test_opensearch_ac3_live \
  tests.test_opensearch_sidecar_recovery_live -v
```

The live sidecar test is a same-cluster, distinct-index writable cutover. It is
not a cross-cluster restore and does not prove cross-index atomicity.
