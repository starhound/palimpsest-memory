# OpenSearch protected review (opt-in, authority-side)

OpenSearch authority deployments keep the legacy shared-trust contract by
default.  A read-write credential can submit proposals, approve them and write
memories directly.  Protected review is an explicit opt-in for the OpenSearch
MCP authority that separates proposal submission from independent review and
blocks direct mutation paths before their handlers run.

## Enabling the mode

Serving requires an OpenSearch authority with a native credential registry
and a dedicated candidate index:

```bash
python -m adapters.palimpsest_mcp_http \
  --storage-backend opensearch \
  --namespace "$NAMESPACE" --workspace "$WORKSPACE" \
  --credential-registry-index "$CREDENTIAL_INDEX" \
  --authority-candidate-index "$CANDIDATE_INDEX" \
  --authority-proposal-evidence-key-file "$PROPOSAL_EVIDENCE_KEY_FILE" \
  --authority-audit-index "$AUDIT_INDEX" \
  --protected-review
```

`--authority-proposal-evidence-key-file` is required for protected review
serving on OpenSearch, even when OpenSearch authentication is configured.  It
names an operator-owned private regular file (owner-only `0600`, one hard link)
containing exactly 32 raw random bytes.  The key is held by the authority
process outside mutable storage and is independent of OpenSearch credentials;
it authenticates protected proposal decision evidence.  Never store it in
OpenSearch, logs or repository files.  Missing or unreadable files fail startup
and runtime key unavailability or a proof sealed under another key fails closed
with `protected_review_unavailable` and no effects.  Keep the same key across
restarts; key loss/rotation invalidates outstanding sealed claims (finish or
discard them before rotating).  See `docs/opensearch-protected-proposals.md`.

Initialize a **fresh** credential index with `--initialize-authority ...
--protected-review --credential-registry-index ...` before serving.  The
protected credential mapping adds a `protected_grants` field to the principal
document; enabling protected mode against an existing legacy credential index
fails closed with a schema mismatch instead of silently rewriting it.

In embedded use, both the registry and the app must opt in:

```python
from adapters.opensearch_authority_mcp import create_authority_app
from adapters.opensearch_credential_integration import OpenSearchAuthorityCredentialAdapter
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry

registry = OpenSearchCredentialRegistry(
    credential_backend, namespace, workspace, protected_review=True)
registry.initialize()
app = create_authority_app(
    authority, OpenSearchAuthorityCredentialAdapter(registry),
    candidate_service=candidates, audit_chain=audit_chain,
    protected_review=True)
```

`--protected-review` on OpenSearch without `--credential-registry-index` (or
without `--authority-candidate-index` when serving) is a startup error.  The
embedded app rejects static `AuthorityCredentials` and any registry that was
not initialized with `protected_review=True`.  There is no fallback to the
legacy shared-trust mode.

## Principals and live grants

Protected capabilities live in the native credential registry and are bound to
the authority namespace/workspace and an optional expiry:

```python
proposer = registry.provision_protected(
    "proposer", "deployment", workspace, "proposal_submit")
reviewer = registry.provision_protected(
    "reviewer", "deployment", workspace, "proposal_review",
    expires_at="2026-12-18T00:00:00Z")

# Grant/revoke are CAS updates on the same principal document as credentials.
registry.grant_capability(principal_id, "proposal_review", expires_at=...)
registry.revoke_capability(principal_id, "proposal_review")
```

- A principal can hold one of `proposal_submit`, `proposal_review` or
  `proposal_receipt`, never more than one in the same scope.  Each capability
  is a separate authenticated principal.  `proposal_receipt` is the separately
  authorized, read-only, content-free committed-decision lookup; see
  `docs/opensearch-protected-proposals.md`.
- `proposal_submit` may call only `candidate_capture`,
  `candidate_capture_automatic`, `candidate_inspect`, `candidate_list`,
  `capture_consent_inspect`, `capture_consent_history`, `capture_consent_set`,
  `memory_health` and `memory_usage`.  Candidate inspection/listing is
  owner-scoped; foreign and absent proposals produce the same `not_found`
  refusal.
- `proposal_review` may call only `candidate_inspect`, `candidate_list`,
  `candidate_review_preview`, `candidate_review_approve`, `candidate_approve`,
  `candidate_recover`, `candidate_reject`, `memory_health` and `memory_usage`.
  It cannot capture proposals.
- Generic reader credentials retain read-only tools.  Generic read-write and
  admin credentials have **no** memory, candidate, retention, BSC, document,
  conflict or attribution mutation capability in protected mode; admin
  credential-management actions remain admin-only.
- Every protected request authenticates the native credential again, then
  re-reads the live principal/credential/grant document.  `Principal`
  capabilities are only an early hint.  Revocation, credential revocation and
  grant expiry committed before the decision request win; `expires_at` is
  checked with the server clock at authentication and again at decision time.
  Protected capability principals report `credential_role: write` from
  `memory_health` so existing write-token health checks can reach the protected
  operations they are allowed to call; the capability matrix still blocks
  direct mutations.

## Exact preview envelope and decision binding

`candidate_review_preview(candidate_id, operation="candidate_review_approve")`
is reviewer-only, requires the live `proposal_review` grant and persists one
immutable preview aggregate document in the candidate index.  `operation` is
bound into the envelope; use `operation="candidate_review_reject"` for a
rejection preview.  The returned envelope contains:

- `version`, `operation`, `namespace`, `workspace` and `scope`
- `target`/`candidate_id`, candidate `revision`,
  `candidate_revision_sha256` (stable proposal identity), `content_sha256`,
  `confirmation_sha256`, `turn_id`, `source_sha256`, `owner_actor`
- `memory_id` (the deterministic authority target), `staged_memory_id`,
  `authority_expected_revision`, `source`, `category`
- `reviewer_principal_id`, wall-clock `expires_at` (300 seconds) and
  `review_envelope_sha256`

`candidate_review_approve` (and the protected aliases `candidate_approve`
and `candidate_recover`) require the exact `candidate_id`,
`confirmed_content_sha256`, `review_envelope_sha256`, `expected_revision`
(the previewed candidate revision) and a unique `request_id`.
`candidate_reject` requires the exact `candidate_id`, `request_id`,
`review_envelope_sha256`, `expected_revision` and optional `reason`.

The decision re-verifies, against the live candidate aggregate and persisted
preview document:

- the preview belongs to this reviewer, operation and candidate;
- the stable proposal digest and every static envelope field are unchanged
  (content, owner, writer/source binding, metadata, scope, target, memory id);
- the candidate revision equals the previewed revision (fresh decision);
- the preview is unexpired by the server wall clock;
- the reviewer capability is live and unexpired immediately before mutation;
- the reviewer differs from the proposal owner and only one capability is held;
- the confirmation digest equals the exact stored statement.

Any mismatch, wrong reviewer, stale revision, changed content, wrong
confirmation, expired preview or missing preview returns `conflict` (or
`request_denied` for a revoked/expired capability or credential) before the
candidate or authority documents change.

## Replay, races and attributed audit

- A fresh protected approval first commits one immutable, sealed
  `review-claim-<candidate_id>` candidate decision claim after the credential
  decision claim.  The claim binds the exact candidate revision/stable digest,
  content and confirmation digests, operation/decision, request id, review
  envelope digest, reviewer principal, staged and deterministic authority
  memory ids, source/category and credential gate epoch.  Its creation
  acknowledgement is observed with the authority wall clock bracketed by
  monotonic samples and must be strictly before the preview `expires_at`; the
  proof is HMAC-authenticated by the dedicated authority evidence key and
  bound to the claim payload/storage version.  A provisional/unsealed claim,
  equality at the deadline, a lost acknowledgement or missing/wrong key
  authorizes no candidate or authority effect.
- Only after the sealed decision claim does approval stage/review the candidate
  aggregate (binding the reviewer actor and `request_id`), activate the staged
  memory, and promote the deterministic authority memory through a durable
  `review-effect-<candidate_id>` provenance record.  The aggregate review CAS
  allows one winner under concurrent approvals; losing different reviewer or
  request claims return `conflict` without an authority effect.
- Before any authority `remember()` dispatch, the promotion effect record must
  durably cross a pre-dispatch boundary by atomic CAS from `reserved` to
  `dispatched`.  Only a `reserved` effect with an absent target proves the work
  was never dispatched and may be claimed for first application exactly once;
  a lost or conflicting dispatch acknowledgement authorizes no target write.
  Once the record is `dispatched` or `applied_observed`, an absent target is
  ambiguous (never applied versus applied then physically removed) and is
  reported unconfirmed (`conflict`) with zero new target writes, including on
  repeated or concurrent recovery from fresh processes.
- An exact retry with the same envelope, payload, reviewer and `request_id`
  returns the same result with `replayed: true` and performs no second
  candidate audit, authority write or audit-chain append.  A fresh request id,
  another reviewer or a different payload/reason over an already-terminal
  decision is refused.
- A committed sealed decision may finish its exact candidate activation and
  authority promotion (or reconcile an already committed effect) after preview
  expiry without minting a new credential decision or candidate review, and
  from a fresh independent process.  The deciding reviewer's live
  `proposal_review` grant is still required, so a revocation that committed
  first denies recovery; a claim that committed first remains ordered before a
  later revocation, but no revoked reviewer can trigger further mutation.
  Recovery and read-only receipts inspect durable authority state: an exact
  active revision-1 target matching content/source/category/creation digest is
  reconciled without a write; a `reserved` effect that provably never crossed
  the pre-dispatch boundary with an absent target is applied once under the
  deterministic promotion request id; a `dispatched` or already observed
  effect whose target is missing/unreadable, or any target that is forgotten,
  superseded by a newer revision, expired, redacted or mismatched, is reported
  unconfirmed (`conflict`) and never recreated, overwritten or reported as
  confirmed.  The deterministic memory id alone is never evidence of an effect.
- Confirmed protected decisions append one audit-chain event attributed to the
  reviewer principal, with a deterministic audit event id derived from scope,
  operation, principal and `request_id` and content-free digest/id details
  (`review_envelope_sha256`, `review_event_id`, `candidate_id`, `memory_id`).
  The resulting `review_event` includes the deterministic event id, reviewer
  principal, operation, revision, request id, envelope digest and timestamps.
  Pre-decision refusals and replay leave the audit chain unchanged.
- `candidate_decision_receipt` is strictly read-only and never performs
  recovery.  `committed`/`decision_committed` mean the candidate decision was
  committed; only `authority_effect.confirmed: true` with state
  `active_revision_1` (and a non-null `receipt.memory_id`) means the exact
  authority memory effect was observed.  `receipt.expected_memory_id` and
  `authority_effect` distinguish reserved/not-applied, forgotten, superseded,
  expired, redacted, removed/unconfirmed and verified-active states without
  revealing candidate content.

## Denied and unsupported paths

Protected mode is default-deny at the authority MCP boundary.  Before any
handler runs it refuses direct and alternate mutations from proposer, reviewer,
generic writer and admin credentials, including:

- `memory_remember`, `memory_correct`, `memory_forget`,
  `memory_set_retention`, `memory_retention_execute`;
- candidate capture by non-proposers and any candidate approval/recovery/
  rejection by a non-reviewer or without the exact envelope;
- literal BSC writes, document sync (`memory_doc_sync`), conflict resolution
  and retrieval-attribution feedback when those optional surfaces are enabled;
- raw generic promotion paths (`candidate_approve`, `candidate_recover`,
  `semantic_candidate_*`) and any unknown write tool.

These include the authority calls made by Hermes native memory writes and
background-review create/edit/forget.  In addition to candidate promotion,
protected mode implements the explicit add/edit/forget proposal contract in
`docs/opensearch-protected-proposals.md`: both Hermes origins submit exact
proposals (`memory_proposal_submit`), an independently authenticated reviewer
previews and decides them, fresh decisions serialize with revocation on the
reviewer credential document CAS, and a separately granted `proposal_receipt`
capability can read committed receipts after preview expiry.  Direct mutation
paths remain refused rather than approximated.

## Semantic refusals and limits

Protected refusals are MCP tool errors whose text ends with the stable code
`request_denied`, `conflict`, `not_found` or `invalid_request` (the MCP
framework may prefix `Error executing tool <name>: `).  Denials return before
candidate/authority/audit writes and never include proposal content or token
material.

Explicit limits:

- **Cross-document writes after the atomic claim.** Fresh reviewer decisions
  first commit a durable credential-document claim that serializes with
  revocation, credential revocation, rotation and grant expiry across
  processes.  Preview/proposal/candidate aggregates, authority memory
  documents and the audit chain are still separate OpenSearch documents after
  that claim; an audit-chain append failure after a confirmed write is
  reported as unconfirmed by the existing authority error contract, and exact
  retry/receipt lookup reconciles once.  See
  `docs/opensearch-protected-proposals.md` for the add/edit/forget contract and
  post-expiry read-only receipt lookup.
- **Same-trust deployment.** The in-process tests run under one OS user.
  Anyone who can write the OpenSearch indexes, credential documents or bearer
  tokens directly can bypass the authority.  Protected review proves
  authority-level capability separation, not OS or human identity isolation.
- **Schema migration.** The protected credential index mapping is opt-in and
  differs from the legacy credential mapping.  A legacy credential index must
  be replaced/re-initialized for protected deployments; the mismatch fails
  closed rather than silently altering startup schema.
- **No live qualification here.** This patch's regression tests use the
  in-memory OpenSearch fixture only; live disposable-node qualification and
  host qualification are separate tasks.
