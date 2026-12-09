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
- New indexes declare `_meta.revision_retention =
  "palimpsest-authority-revision-retention-v1"`. An index created before this
  generation remains readable, but `set_revision_retention` fails closed until
  the operator runs `--initialize-authority`; the upgrade only raises the
  mapping marker and never runs on a read or write path.
- `release_revision_retention` removes a pending or suppressed policy from
  exactly one revision with the caller's CAS revision and exact readback. It
  never changes another revision's deadline, and it refuses a deleted revision
  or a `revision_deleted` tombstone rather than reviving it.
- Current, point, interval and historical-lexical recall check the exact
  revision being returned. Suppressing a corrected tip therefore leaves its
  predecessor searchable, matching SQLite's per-fact retention; a record-wide
  `expires_at` still hides every revision and is never relaxed. Provenance and
  retained-revision evidence reads apply the same rule: a suppressed or
  deleted revision's content is withheld, while its SHA-256 and correction
  events remain verifiable. Unknown policy state fails closed.

### Native target readback

`palimpsest.revision_retention_migration.plan` stays the read-only SQLite
source contract, and `require_representable` still refuses a partial or
divergent chain for a single record-wide translation. Native per-revision
retention can now represent that boundary, so the contract adds a target half:

```python
native = native_plan(report, authority=authority)
readback = read_native_target(native, authority)
```

`native_plan` binds each fact in the source `chain_order` to the deterministic
native record id and its exact revision, using authenticated
`cluster_name`/`cluster_uuid`/`index`/`index_uuid` identity. A caller-supplied
target identity must equal that verified identity. `read_native_target` reads
each record back and refuses a missing record, a chain-length mismatch, a
record-wide deadline, a divergent deadline or policy, and over-retention on an
unscoped fact. The returned receipt binds the source plan digest, native plan
digest and every per-revision readback; a source-only plan is never treated as
proof of target state.

## SQLite-global document recall

Native memory documents stay owner-scoped by default. Exact SQLite workspace
parity is an explicit, default-off compatibility mode, exposed on the shipped
launcher next to the document index:

```console
palimpsest-mcp-http --storage-backend opensearch \
  --authority-memory-documents-index memory-documents \
  --authority-memory-documents-compatibility sqlite-global-v1 \
  --credential-registry-index credentials
```

The helper `_authority_memory_documents(store, index, *, compatibility_mode=,
recall_authority=)` accepts the same contract; the mode refuses to construct
without the ordinary recall authority, and that authority must share the
namespace/workspace and use a different concrete index. Ordinary hybrid recall
then consumes the derived entries. `MEMORY.md` and `USER.md` paragraphs are
written as ordinary workspace-global recall entries with
`source=document:<name>` and `category=general` or `user_pref`, matching SQLite
`doc_sync`. A new snapshot creates/replays current entries and then withdraws
entries that disappeared. An unchanged snapshot is an exact replay: no
duplicate entries and no document rewrite. An empty snapshot withdraws every
entry for that document; SQLite `doc_sync` rejects blank base64 instead, so
withdrawal-by-empty-snapshot is an explicit native contract, not a literal
SQLite replay.

Derived entry identities include the owning agent and deployment, so two owners
that sync the same paragraph into one workspace hold distinct entries and one
owner's withdrawal never withdraws another owner's. Re-adding a paragraph that
an earlier snapshot removed revives its own derived entry instead of failing as
an already-bound request id. Recall is reconciled before the conditional
document write so a reconciliation failure leaves the document revision
unchanged and retryable with the same `expected_revision`; if the conditional
write is then refused, the recall view is rolled back to the previous snapshot,
so a failed write leaves both the document and ordinary recall on the old
content. Default mode continues to keep these entries out of ordinary recall;
there is no silent exposure and no SQLite fallback.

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
