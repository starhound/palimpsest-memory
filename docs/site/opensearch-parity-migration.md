# Parity limits and migration

## Limitations and migration

### No full SQLite parity

| Capability | SQLite mode | OpenSearch authority |
| --- | --- | --- |
| Active record CRUD | Yes; SQLite transactions and correction lineage | Yes; correct/forget require `expected_revision`. Separate records are not updated atomically. |
| Hybrid recall | Lexical, BSC and entity; optional embedding rerank of admitted candidates | Lexical, k-NN and entity candidate retrieval, then BSC fusion with provisional weights |
| Browse and inspect | Yes | Yes, bounded |
| Request-ID replay | Yes | Creation and current-revision correction replay are supported; semantics and scope differ from SQLite. |
| Capture turns and review candidates | Yes | Opt-in candidate tools, actor-scoped capture consent, and separate review. Approved candidates can enter ordinary hybrid recall. This does not establish automatic Hermes capture. |
| Evidence records, provenance graph, stale revalidation | Yes | With `--authority-evidence-index`, current hybrid recall filters evidence by returned record ID before checking up to 100 candidates against the exact revision and content. Older evidence indexes require OpenSearch derived-field search. Review is a one-shot, audited approved/rejected decision bound to the authenticated scoped reviewer identity; caller-supplied provenance metadata is never a verdict, and rejection suppresses the provenance edge. No historical graph. |
| Revision history | Yes | New corrections record lineage, actor and optional request ID in the same conditional write. Exact per-record replay works while the corrected revision remains current. Exact audit metadata lookup is opt-in. History is withheld after expiry or forget; older snapshots are not reconstructed as ledger events. |
| Temporal recall | SQLite eligibility and ranking policies | Bounded vector-candidate recall via `as_of`, `overlap_start`, or `overlap_end` for revisions with stored validity and embeddings |
| Literal BSC associations and sequences | Yes | Opt in with `--authority-literal-bsc-index`. Linked projections require a current source. Strict mode adds admin-attested support and visibility checks for linked projections only. Literal associations and sequences default to 8,192 dimensions. Both MCP surfaces advertise 256–65,536 dimensions, matching the shared encoder’s minimum; direct SQLite backend calls can accept larger widths. Pagination is not a snapshot. |
| Retrieval attribution | Yes | Opt in with `--authority-attribution-index`, `--authority-attribution-key-file` (a private file with 32 raw bytes), and native credentials. Receipts and feedback are owner-scoped. Current, point-in-time, and half-open interval retrieval receipts are available; every receipt binds the canonical selector and exact retained revision. |
| Retention preview/execute and expiry | Yes | Bounded preview and per-record conditional writes; partial batches are reported, not rolled back |
| Hermes durable memory documents | Partial | Optional `--authority-memory-documents-index` exposes authenticated `memory_document` and `memory_doc_sync` for `MEMORY.md` / `USER.md` in a dedicated OpenSearch index. Reads/writes are owner-scoped; writes verify strict base64 UTF-8 bytes, SHA-256, expected revision and conditional OpenSearch revision before readback. The owner-keyed snapshot is replaced with one conditional write. On authenticated readback, OpenSearch derives `entries` and `entry_count` from the verified snapshot using the same splitter as SQLite; no mapping change or reindex is required. Index creation is explicit via `--initialize-authority`. Ordinary hybrid recall stays owner-private by default; add `--authority-memory-documents-compatibility sqlite-global-v1` to opt the same sync into SQLite-global workspace recall, where paragraphs become ordinary `document:<name>` entries (`user_pref` for `USER.md`, `general` for `MEMORY.md`), replacement withdraws removed paragraphs, and each owner's entries are keyed separately so one owner's withdrawal cannot withdraw another owner's. A refused document write rolls the recall view back to the previous snapshot. SQLite `doc_sync` rejects blank base64, so an empty snapshot withdrawing every entry is a native contract rather than a literal SQLite replay. There is no SQLite fallback or automatic turn capture. |
| Scoped audit chain and checkpoints | Yes | Opt in with `--authority-audit-index`. For signing and anchored verification, configure matching Ed25519 PEM files with `PALIMPSEST_AUDIT_SIGNING_KEY` and `PALIMPSEST_AUDIT_VERIFY_KEY`. The signing file must be owned by the server user and not accessible to group or others. Signing requires a native registry admin; audit appends are not atomic with memory writes. |
| SQLite schema migrations | Yes | Not applicable; mapping is fixed |
| Credential provisioning/rotation API | Yes | Opt-in native registry via `--credential-registry-index`; offline `--bootstrap-admin` requires `--admin-agent` and `--admin-deployment` and returns a credential once on stdout. Protect that output. Static tokens remain the default. |
| JSON HTTP `/v1/dispatch` and full viewer backend | Yes | Optional in-process JSON supports health, opt-in current browse, and opt-in exact revision metadata, not the full SQLite dispatch surface. The separate read-only MCP viewer bridge is not a full viewer backend. |
| Supervised drain | Yes | Opt in with `--drain-on-exit` on POSIX. New calls are refused and active calls get bounded time to finish. Forced exit can leave write outcomes unknown. |
| Hermes built-in/background memory flows | Yes, against SQLite | The native store is separate from automatic capture. The pinned CLI is gateway-backed and supplies author attribution on human turns. The callback rejects that metadata rather than treating it as capture authorization. No automatic CLI, gateway, TUI, or general background capture is supported at this pin. |
| Derived vector projections | Yes | Not used; the vector is authoritative |

The native Hermes provider does not persist the raw transcript or tool output
through turn capture. Attaching an MCP client alone does not install the Hermes
provider or enable capture. See the Hermes integration's setup instructions for
scope, credentials, and workflow limits.

### Public-only operation classification

The registration inventory reports 157 public MCP tools that have no same-name
authority registration. A name difference is not a missing capability: the
authority registers several operations without the public `memory_` prefix, and
several public operations map to a deliberately different authority contract.
[`contracts/ac4_surface_classification.json`](https://github.com/starhound/palimpsest-memory/blob/feat/opensearch-sqlite-parity/contracts/ac4_surface_classification.json)
therefore traces every one of the 157 registrations to its canonical operation,
dispatch owner, defining handler and source line, SQLite tables or process
state, and either the authority tool that covers it or the evidence-backed
non-goal subsystem. Regenerate or verify it with:

```bash
python scripts/ac4_surface_classification.py --check
```

The contract is enforced by `tests/test_ac4_surface_classification.py`; a stale
contract, an untraced handler, or a registration without a verdict fails the
suite. The current classifications are:

| Class | Registrations | Meaning |
| --- | --- | --- |
| `authority_equivalent` | 17 | Same canonical operation on the authority surface, sometimes under a different MCP tool name; selected only when the authority server runs |
| `authority_conditional` | 2 | Implemented only when `memory_documents` is configured (`memory_document`, `memory_doc_sync`) |
| `authority_substitute` | 5 | The user intent is served by a different, bounded authority contract: `search` -> `memory_search_hybrid`, `search_page` -> `memory_search_hybrid_page`, `retrieval_attribution` -> `memory_retrieve_with_attribution`, `ingest_turn` and `candidate_enqueue` -> `candidate_capture` |
| `local_subsystem_non_goal` | 133 | The handler owns SQLite-only state or local process state with no authority service; listed by subsystem below |

The 133 non-goal registrations resolve to eleven traced subsystems: code index
(`code_*` tables), research layer (clarifications, episodes, learning,
consolidation), improvements layer (prospective memory, intent routing,
usefulness ledgers), local sessions and pins, working memory, preference
lifecycle, memory lifecycle/trust/rehearsal/staleness/entity identity/filtered
audit, SQLite BSC projection bookkeeping, the candidate review workflow
(batch proposal, duplicate groups, explanation, retry, reviewer approval),
source connectors (registration, ACL, Git refresh, upload preview), local
Service/admin features, and the compound canary status tool. These are not
advertised on any OpenSearch service or client surface. Excluding them is an
explicit scope decision, not a claim that SQLite and OpenSearch behave
identically.

The authority server never constructs a SQLite `Store`
(`tests/test_opensearch_authority_mcp.py::test_authenticated_crud_is_sqlite_free_and_fail_closed`
patches `sqlite3.connect` to fail), so a non-goal cannot silently execute
SQLite work in authority mode; the operation is simply absent or refused.

### Same-name schema differences

Five shared tool names have different input schemas. They are resolved
semantically, not by copying one schema over the other, in
[`contracts/ac4_shared_schema_semantics.json`](https://github.com/starhound/palimpsest-memory/blob/feat/opensearch-sqlite-parity/contracts/ac4_shared_schema_semantics.json):

- `memory_correct`, `memory_forget` and `memory_set_retention` require
  `expected_revision` on the authority so a concurrent correction cannot be
  overwritten or forgotten under a stale handle. SQLite reads the current row
  inside its transaction; its public schema stays unchanged. The typed client
  exposes only the revision-guarded form.
- `memory_retention_preview` uses backend-specific policy version strings. The
  authority validates `opensearch-retention-v1` and refuses any other value
  before selecting candidates, so a SQLite preview hash cannot be replayed.
- `memory_search_hybrid` exposes a validated subset of controls (limit <= 20,
  relationship, typo, temporal and prefetch). Policies the authority cannot
  enforce are absent and fail tool validation instead of being ignored.
  `AuthorityClient.search_relationships()` and `search_typos()` require the
  server's per-response mode confirmation.

Two further differences appear only with opt-in subsystems. The authority
`memory_audit_verify` does not accept a caller-supplied `public_key`; trust is
fixed by server configuration. `memory_evidence_append` requires the exact
`id`, `source_id`, `source_hash`, `source_version` and `request_id` so evidence
is bound to the current authoritative revision instead of caller-asserted
provenance. Both are listed in the opt-in inventory report.

The typed client covers every registered authority tool except eleven
explicitly raw-only operations that need an admin credential, a
principal-bound source binding, or the confirmed gateway capture consumer
(`palimpsest/authority_client.py:RAW_ONLY_AUTHORITY_TOOLS`), plus the two
conditional Hermes document tools. A registration that is neither typed nor
declared raw-only fails the suite.

### Hermes capture contracts

The repository-side gateway consumer exists (`GatewayTurnCapture` in
`integrations/hermes/authority.py`, default off per profile) and refuses
malformed or unconsented completions. It cannot be invoked through the pinned
Hermes host because that host base has no receipt-bearing committed-turn hook.
Exact source evidence at Hermes `a428f5344f777ccafe389c79d5b09384abef1437`:

| Host path | Observed contract |
| --- | --- |
| `agent/memory_manager.py:486-519` | `sync_all` submits `provider.sync_turn` to a background worker and returns no durable receipt; a caller cannot distinguish committed, failed or still-pending capture |
| `agent/conversation_loop.py:1380-1394` | `_notify_context_engine_turn_complete` calls `on_turn_complete` fail-open with copied messages; delivery is not bound to a capture receipt |
| `gateway/run_inbound_hooks.py:63` | `post_gateway_admission` is offered once at ingress, before the turn commits |
| `gateway/stream_consumer_transport.py:494-525` | Telegram `_first_send` treats transport success as completion and never checks a capture receipt |

The provider now consumes the additive host contract that closes that gap
(`hermes.committed_turn.v1`, implemented in the Hermes tree at
`9903903a6c903ec9bdf55aa035513e714d2e9b5e`). `PalimpsestProvider` declares
`committed_turn_capture_api_version = 1` and implements
`on_committed_turn(envelope)`. The host emits only after the exact
user/assistant pair is durably committed and the final delivery is confirmed;
the provider revalidates the schema version, the exact input bytes against
`input_sha256`, the assistant digest, two distinct row ids, the profile, the
registration generation, the request identity, the surface and
`delivery.confirmed`. On success it reads `capture_consent_inspect` with the
profile's own write credential and writes exactly one
`candidate_capture_automatic` candidate whose content is a digest-bound turn id
and whose only fact is the extracted `remember that …` statement — never the
turn text, the assistant reply, a locator or a credential. Replays keyed by
`replay_id` are idempotent within the provider instance, a changed payload under
the same replay id is refused, and a stale generation or unverified write is
reported as refused, not success. A host that predates the contract simply never
calls the callback, so older hosts are unaffected.

Surfaces the host contract does not cover remain explicit: TUI capture has no
display-ack receipt, restart replay of a settled admission emits no capture,
and decorated/footer deliveries are refused rather than guessed. Capture is
still off unless the scoped writer holds an explicit current consent grant.


### Exact audit revision metadata

Add `--authority-exact-revision-metadata` when serving MCP with
`--storage-backend opensearch` to register `memory_select_retained_revision`.
An authenticated reader can call it with `id` and a positive integer `revision`.
It returns metadata and the content digest, not the snapshot text, vectors, or
evidence bodies. It never substitutes the latest revision for a missing one.
A retained revision that opened and closed at the same instant remains
selectable here, but is excluded from temporal recall. The lookup does not
expose historical evidence or attribution.

The same MCP opt-in also registers the read-only
`memory_select_correction_edge` tool. Pass a memory `id` and a committed
`event_id` from `memory_correction_history`. The response contains only the
versioned edge, its event ID, and the exact `before` and `after` revision
selectors for that memory. Both endpoints must still be retained; it does not
reconstruct missing endpoints. The loopback `AuthorityClient` exposes
`select_correction_edge(id, event_id=...)` and confirms scope and read role
before sending the selectors. It refuses unbound responses and does not fall
back to another operation or backend.

The transport-independent `OpenSearchService` likewise requires explicit
`enable_exact_revision_metadata=True` at construction for
`select_retained_revision`. With the option off, both dispatch spellings
return `unknown_operation` for an authorized principal. Correction-edge
selection is MCP-only; it is not part of trusted dispatch or the JSON adapter.
The service does not register a JSON HTTP listener.

With native retrieval attribution enabled, an authorized writer can pass `as_of`
to `memory_retrieve_with_attribution` as an explicit-offset timestamp. The
receipt binds the canonical UTC instant and exact retained revision. Equivalent
offsets replay the same receipt. The response confirms the canonical `as_of`
even when no evidence qualifies. Omitting `as_of` or sending JSON `null`
preserves the current-retrieval response and receipt format. Historical
eligibility is rechecked before committing a receipt
and again before returning content. A concurrent change can leave a committed
receipt without a delivered result.

Pass `overlap_start` and/or `overlap_end` instead of `as_of` for a half-open
`[overlap_start, overlap_end)` attribution. Bounds require explicit UTC offsets,
cannot be combined with `as_of`, and must name a non-empty interval. The receipt
binds both canonical bounds and the exact retained revision that overlapped the
interval, and the response confirms the canonical bounds even when no evidence
qualifies. Interval eligibility is rechecked before committing a receipt and
again before returning content, so a concurrent correction can leave a committed
receipt without a delivered result. SQLite `retrieval_attribution` accepts the
same two optional bounds and applies the same rules.

A shared SQLite and disposable OpenSearch test checks both sides of a
microsecond correction boundary, interval selection on either side of the
boundary, empty-interval abstention, and stable receipt replay for
offset-equivalent selectors. SQLite names the selected fact ID, while OpenSearch
names the record ID and exact retained revision. This verifies those cases, not
receipt interchange or full attribution parity.

The Python client exposes `AuthorityClient.retrieve_attribution_at(query,
as_of=...)` and `retrieve_attribution_interval(query, overlap_start=...,
overlap_end=...)`. Both require the dedicated write credential and verify the
configured scope and server capability before requesting a receipt. They refuse
missing or contradictory selector confirmation and do not retry or fall back to
current retrieval.

When both native retrieval attribution and exact-revision metadata are enabled,
`memory_attribution_revision(attribution_id)` resolves an owned receipt to the
literal retained revision it names. `AuthorityClient.attribution_revision()` uses
its configured read credential, which must identify the same owner, and binds the
result to the requested receipt and authority scope. The result includes the
record ID, revision, validity metadata, and content digest, never the historical
text, source string, original query, or evidence body. The lookup does not rerun
recall, substitute another revision, or fall back to SQLite. Missing, forgotten,
or expired records and unavailable revisions are refused. The receipt and memory
readbacks cross two indexes and are not atomic.

A cross-cluster snapshot can preserve the attribution and feedback documents
without making them usable on the restored authority. The receipt index pins
the original authority cluster and index UUIDs, and those UUIDs also bind the
receipt IDs, storage keys, and seals. The native service refuses replay on the
restored authority without writing new receipts. Editing mapping metadata does
not migrate existing handles.

For a separately verified, quiescent restore, trusted offline Python code can
construct `OpenSearchRetrievalAttribution.for_recovery(..., binding=...)` with
the original key, source authority UUID pair and receipt index name, and the
exact restored authority and receipt UUID pairs. The binding must come from
operator-verified snapshot custody, not from whatever index responds. This
mode reads only the original owner's sealed receipt and feedback metadata. It
cannot resolve a receipt to restored memory, rerun retrieval, accept feedback,
initialize an index, or be attached to the MCP listener. It is not a live
attribution migration or a proof that restored memory content matches a receipt.

The offline CLI exposes the same read-only operation. With the restored
authority connection configured, set `PALIMPSEST_ATTRIBUTION_RECOVERY_TOKEN`
to an active native registry credential for the original receipt owner, then
run:

```bash
palimpsest-mcp-http --storage-backend opensearch \
  --namespace "$NAMESPACE" --workspace "$WORKSPACE" \
  --credential-registry-index "$REGISTRY_INDEX" \
  --authority-attribution-index "$RESTORED_RECEIPT_INDEX" \
  --authority-attribution-key-file "$ORIGINAL_KEY_FILE" \
  --read-authority-attribution-receipt "$ATTRIBUTION_ID" \
  --authority-attribution-recovery-source "$SOURCE_CLUSTER_UUID" "$SOURCE_AUTHORITY_UUID" "$SOURCE_RECEIPT_INDEX" \
  --authority-attribution-recovery-target "$TARGET_CLUSTER_UUID" "$TARGET_AUTHORITY_UUID" "$TARGET_RECEIPT_UUID"
```

Add `--authority-attribution-feedback-id "$FEEDBACK_ID"` to return that
owned feedback receipt instead. Success prints one JSON object and exits
without opening a listener. A wrong owner, key, or pin exits with no receipt;
the operation never initializes or repairs an index.

### Historical and interval evidence references: parity blocked

Point and interval recall can admit an exact normalized phrase on an already
discovered, eligible revision whose vector similarity is below the usual
threshold. Such a result reports `opensearch-temporal-revision-phrase-v1` and
still requires full query support on that revision. With the default layouts,
the bounded current-text and vector searches must find the record first.

The experimental `PALIMPSEST_OPENSEARCH_AUTHORITY_HISTORICAL_LEXICAL=true`
setting selects a separate `palimpsest-authority-v3-historical-lexical` index.
Use a fresh, dedicated index; this does not upgrade existing indexes in place
and cannot be combined with the operational layout. Corrections and supported
SQLite imports index retained text in the same record as the revision history.
A bounded nested phrase query adds candidates from that text. Integer
microsecond bounds filter the matching revision before the candidate limit;
empty intervals stay auditable but cannot enter phrase discovery. Recall still
checks the exact revision, validity, content, and scope on realtime readback.
Older layouts are unchanged. This does not add broad historical lexical or
hybrid ranking parity, or authorize returning historical evidence references.

The experimental `PALIMPSEST_OPENSEARCH_AUTHORITY_CONFLICT_RESOLUTION=true`
setting selects a separate `palimpsest-authority-v4-conflict` index. Use a
fresh, dedicated index; this does not upgrade existing indexes in place and
cannot be combined with the operational or historical-lexical layouts. The
generation adds only reviewed conflict state to the document: `conflict_status`
and `conflict_group` keyword fields, `conflict_members`, and a stored-only
`conflict_events` list. Resolution changes that state without touching content,
`revision` or `updated_at`, so it never becomes a content update; recall
withholds `unresolved`, `conflict` and `resolved_alternative` at discovery and
again on readback, exactly as the SQLite reader does. The winner, and every
claim without conflict state, stays recallable. `memory_inspect` still returns
the withheld claim with its `conflict_status`. Both claims are written with
their own conditional update: this is not a cross-document transaction, and a
concurrent correction refuses the resolution instead of guessing.

Point and interval selectors choose memory revisions. Passing
`include_evidence_references: true` alongside `as_of`, `overlap_start` or
`overlap_end` additionally returns reference-only evidence IDs for those exact
revisions; omitting the flag keeps temporal recall without any evidence
references, and current recall keeps `source_provenance`. The MCP regression
`test_mcp_withholds_exact_retained_evidence_without_visibility_policy` still
pins the default-off shape for both point and interval recall.

The visibility policy is `already-recalled-revision-v1`: a caller may learn that
a reference exists only for a revision it already recalled at that selector,
under its own scope and read credential. It is not a new credential role and it
is not a body-read grant. Each edge carries the bound
`record.id`/`record.revision`/`record.content_sha256` and the
`evidence.id`/`evidence.revision`, along with `evidence.stale_status` and
`evidence.review_status`. Bodies, sources, provenance payloads, review
verdict text and body digests never appear; bodies stay behind the exact-current
`memory_evidence_read`. The join behind it
(`OpenSearchProvenance._recall_temporal_graph`) validates retained revision
identity, present-day evidence status, review rejection, staleness and the exact
source binding. Rejected, closed, stale, expired or revision-mismatched evidence
yields no edge. Candidate overflow fails closed: no edges for that page plus
`truncated: true`, so an empty list never proves there is no evidence. The
response is not a cross-record snapshot, and the flag is refused with
`relationship_policy`, `typo_policy`, `expansion_policy`, `normalization_policy`,
`diversity_policy` or `subject_id`.

SQLite accepts the same default-off `include_evidence_references` flag on
`search_hybrid` and returns `evidence.id` plus `evidence.relation` for rows the
caller already recalled, reusing the attested exact-revision lookup. SQLite
stores ID-only evidence links; only links attested at write time to an exact
revision can be surfaced, and a legacy ID-only link is never attributed to a past
revision by inference. Because SQLite's discovery budget returns no references
instead of a partial set, an over-budget lookup is indistinguishable from "no
evidence" there; the native path reports that case as `truncated`. SQLite also has
no evidence review status, so `review_status` is a declared native-only field
rather than a faked parity value.

SQLite's public evidence append still stores ID-only links.
`contracts/operations.py` accepts temporal selectors for recall but only
memory IDs and a relation for evidence links, alongside caller-supplied
provenance. An internal SQLite opt-in can bind a newly inserted link to the
exact revision ID and a digest of its persisted content in the owning write
transaction. Replaying a legacy link does not upgrade it, and caller metadata
cannot supply the binding. The private exact lookup withholds receipts after
expiry or forget, even when the underlying rows remain. Linked evidence still
places the revision on a retention purge hold; withholding is not erasure.

The SQLite recovery drill includes the attestation table in its ordered row
commitments and checks those commitments before publishing a recovered copy.
This does not establish public historical visibility, evidence revocation
policy, reverse discovery, or cross-backend recovery for these receipts. Do not
use the private lookup as an authorization decision.

A shared contract needs an authority-attested revision binding at write time
and a read policy for reference visibility, including who can see an ID after
correction, expiry, forget, or evidence revocation. Existing ID-only links
must not be attributed to past revisions by inference. The SQLite link key
starts with `evidence_id`, not `memory_id`; adding a `LIMIT` to a reverse
lookup would bound the returned rows, not the work. A future implementation
needs an indexed scoped revision lookup, a fixed discovery budget with an
overflow signal, and tests that verify the read plan and fail-closed behavior.
Native discovery already caps candidates with a sentinel hit in
`OpenSearchProvenance._recall_candidates`; it budgets by source ID, so
other revisions can consume that budget. Do not attach the current graph to
historical results or expose the internal temporal join as a fallback.

See [opt-in recall extensions](opensearch-retrieval.md) and [Git document sync](opensearch-git.md) for the separate contracts.

### Migration

The current-record export writes to a dedicated export index. A separate
operator command, [palimpsest migrate sqlite-to-opensearch](backend-switching.md#move-sqlite-facts-to-opensearch), backed by `palimpsest.sqlite_authority_import.import_current_records`,
imports a supported subset of scoped facts into a pre-initialized, dedicated
authority index. It preserves valid intervals and verified linear correction
chains, including historical vectors and correction event metadata. The
private checkpoint records the original SQLite fact and event IDs; SQLite
request receipts do not become native retries. Stop and drain both sets of
writers, prevent new writes until verification finishes, run only one importer,
and use a separate checkpoint path. Dry-run first: it does not write or refresh,
so `search_visible_empty_only` means no documents were visible to search, not
that the destination is empty. An apply, including replay of a completed checkpoint, requires an
operator identity with count/search access to all documents and
`indices:admin/refresh` on the exact dedicated index, in addition to the usual
metadata and document permissions. A fresh apply refreshes the index and
requires a complete zero count before saving a checkpoint or importing.
Before extending an incomplete import, the importer reads every planned ID:
committed rows must match, pending rows may be missing but must match if
present, and unprepared IDs must be absent. It then refreshes the index and
requires the complete count to match the reconciled rows before writing. Final
verification reads every planned ID and refreshes again before counting, so an
unrefreshed unrelated record cannot be overlooked on completed replay.
The count is an exact, pipeline-disabled search across primary shards. A timed
out or early-terminated response, skipped shard, or approximate total cannot
establish destination emptiness or completeness. The search credential must
see every destination record.
A resumed dry run only reconciles planned IDs (also for complete checkpoints)
and reports `planned_range_reconciled` and `reconciled_present_count`. This
read-only check does not cover unrelated destination IDs. Neither refresh nor
count replaces final verification or the operator's writer fence. The import
refuses unsupported state, including retention holds and delete policies,
evidence, candidates and credentials. If an operator enables
`allow_source_vector_cleanup=True`, eligible pending vector-cleanup jobs are
counted and remain on SQLite; the import does not complete them. It embeds each new
batch before writing and saves it in the private checkpoint. Resume reuses that
batch without re-embedding, and refuses records that differ from the saved digest.
The checkpoint can hold pending fact text and vectors; restrict access to it.
There is no automatic migration, dual-write, or fallback. A SQLite derived
vector index is not an authority corpus and will fail the mapping checks.

If you are evaluating a future cutover:

1. Keep SQLite authoritative and keep its backup/recovery evidence current.
2. Create a **separate** new authority index for the target scope.
3. Re-ingest a reviewed, synthetic or explicitly approved subset with
   `memory_remember`, using stable `request_id` values that you record.
4. Compare record counts, sampled content and positive/negative recall against
   the SQLite source. Expect provenance, history and candidate state to be
   absent; decide whether that loss is acceptable.
5. Exercise restart, embedding outage, index degradation and an isolated
   snapshot restore.
6. Freeze writes, repeat the comparison under change control, and keep the old
   store intact for rollback.

Do not cut over a live Hermes profile or delete the SQLite store while any of
the following remain true: no parity for the operations you depend on, no
automated migration/backfill, no tested restore path for the authority index,
or no rollback plan for writes accepted only in authority mode. Reverting to
SQLite does not merge authority-mode writes back; those records must be
reconciled explicitly.

SQLite import does not admit `operational` records, and the OpenClaw authority
client does not accept explicit writes in that category. A v1 handle (including
an older runtime) rejects the v2 index, including for retention operations.
Switching back to a separate v1 index does not reconcile v2 writes; keep a v2
handle available for reconciliation. Prefetch exclusion does not exempt
operational records from retention.