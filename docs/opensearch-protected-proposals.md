# OpenSearch protected proposals: explicit add/edit/forget contract (v2)

This document is the API contract for memory changes in protected OpenSearch
authority mode.  It extends `docs/opensearch-protected-review.md` with the
explicit add/edit/forget proposal workflow used by both Hermes write origins,
an atomic reviewer decision fence, and a separately authorized read-only
receipt lookup.

Protected mode remains opt-in.  Legacy shared-trust behavior is unchanged when
`--protected-review` / `protected_review=True` is not set.

## Principals and capabilities

The native OpenSearch credential registry stores protected capabilities in the
principal document.  A principal may hold one protected capability in one
scope; capabilities require separate authenticated principals:

| capability | purpose |
|---|---|
| `proposal_submit` | submit add/edit/forget proposals, inspect/list own proposals, read own memory (generic read credential is separate) |
| `proposal_review` | inspect/list scoped proposals, persist exact preview envelopes, decide approve/reject, recover the confirmed decision audit from a persisted decision intent |
| `proposal_receipt` | read-only, content-free reconciliation of a committed decision (never mutates, never appends audit, survives preview expiry) |

Provision with `registry.provision_protected(agent, deployment, workspace,
capability, expires_at=...)`; grant/revoke with `grant_capability` /
`revoke_capability`.  `proposal_receipt` is a separate capability grant, not
implied by proposer or reviewer credentials.  Actor identity and scope always
come from the authenticated native credential; payload fields such as `actor`,
`owner_actor`, `reviewer_principal_id` or `scope` are rejected by the strict
MCP schema and never trusted.

Protected credential indexes gain the opt-in `protected_review_gate` field in
addition to `protected_grants`; a legacy credential index must be
re-initialized fresh (mismatch fails closed).

## Proposal tools (proposer and reviewer)

All proposal tools are registered only in protected mode.  All mutating tools
use the write/proposer or reviewer credential; denied attempts return a tool
error ending in `request_denied`, `conflict`, `not_found`,
`protected_review_unavailable` or `invalid_request` and leave authority,
candidate, credential and audit state unchanged.

### `memory_proposal_submit`

Arguments (strict object; extra fields rejected):

- `operation`: `"add"` | `"edit"` | `"forget"` (required)
- `intent`: exact non-empty bounded intent text (<= 1000 chars, required)
- `request_id`: unique bounded request id (required; same id + same payload is
  an idempotent replay, different payload is `conflict`)
- `target`: memory id for `edit`/`forget`; must be omitted/null for `add`
- `expected_revision`: exact authority revision for `edit`/`forget`; `0` or
  omitted for `add`
- `content`, `source`, `category`: required for `add`; `content` and `source`
  required for `edit` (`category` omitted); all forbidden for `forget`

The authenticated proposer becomes `owner_actor`; scope is the authority
scope.  The server derives one deterministic proposal id
(`proposal-<sha256>`) and persists an immutable aggregate document in the
dedicated candidate/proposal index containing the exact operation, owner,
scope, target, expected revision, content/content digest, source, category,
intent/intent digest and proposal revision (1).  No memory is written.

Returns a proposal view (`proposal_id`, `operation`, `target`,
`expected_revision`, `content`, `content_sha256`, `intent`, `intent_sha256`,
`owner_actor`, `namespace`, `workspace`, `revision`, `status: "pending"`,
`proposal_sha256`).  The proposer may call `memory_proposal_inspect` and
`memory_proposal_list` for own proposals only; foreign/absent ids return the
same `not_found`.  Reviewers may inspect/list all proposals in their scoped
authority.

### `memory_proposal_preview`

Arguments: `proposal_id`, `decision` (`"approve"` default | `"reject"`).
Reviewer-only.  Requires a live unexpired `proposal_review` grant and a
pending proposal whose owner differs from the reviewer.  For `edit`/`forget`
the preview requires the live authority record to still be active at exactly
`expected_revision`, and captures its base content digest.  For `add` the
target memory id is the deterministic authority id for
`proposal-apply:<proposal_id>`.

The server persists one immutable preview aggregate
(`proposalpreview-<sha256>`) and returns the envelope plus
`review_envelope_sha256`:

- `version`, `operation`, `decision`, `namespace`, `workspace`, `scope`
- `proposal_id`, `proposal_revision`, `proposal_sha256`
- `target`, `expected_revision`, `authority_content_sha256`
- `content_sha256`, `intent_sha256`, `source`, `category`, `owner_actor`
- `reviewer_principal_id`, wall-clock `expires_at` (300 seconds)

### `memory_proposal_decide`

Arguments:

- `proposal_id`, `decision` (`"approve"` | `"reject"`)
- `review_envelope_sha256`, `expected_proposal_revision`
- `request_id`: unique decision request id (exact retry replays)
- `confirmed_intent_sha256`: required exact intent digest
- `confirmed_content_sha256`: required exact content digest for `approve` of
  `add`/`edit`; must be null for `forget` and for `reject`
- `reason`: optional bounded text for `reject` only

Decision re-verifies the persisted preview, reviewer identity, proposal
revision, stable proposal payload, live authority base revision/content hash
and all static envelope fields; any mismatch returns `conflict` before any
mutation.

### Expiry policy and decision commit boundary

Only an irrevocable, authenticated and authorized **durable winning decision**
for the exact scope, intent and proposal revision that committed strictly
before the preview `expires_at` may finish applying after expiry.  The
reviewer credential-document CAS is a revocation-ordering reservation/lock, a
clock read is not a decision, and a provisional or unsealed claim is not a
decision.  The durable decision is the `proposalclaim-<proposal_id>` aggregate
document, created atomically with OpenSearch `_create` only after the
credential revocation fence and exact envelope checks.  Expiry is enforced at
the **authority-observed durable acknowledgement boundary** on the native
OpenSearch backend: the trusted authority brackets the atomic create with its
wall clock and a monotonic reference, and a durable acknowledgement received
strictly before `expires_at` is an upper bound on the commit time.  Before any
effect or review commit is permitted, the authority seals the claim with an
attested `commit_boundary_proof` update bound to the exact claim payload,
revision-1 `_seq_no`/`_primary_term`, create request id, decision, deadline and
observation window.  Client or pre-send timestamps, ingest times, capability
flags, clock rollback/skew, a missing or forged proof, an unsealed provisional
claim, or equality at the deadline all fail closed.

No new decision is sealed at or after `expires_at` (equality at the deadline is
refused), and a pause before the durable claim acknowledgement — including after
the reviewer credential reservation has committed — leaves at most an unsealed
provisional claim that never authorizes effects, in this or a fresh process.
A pause after the claim acknowledgement but before the seal may finish sealing
while the process survives, but a crash there leaves the provisional claim
unconfirmed and does not apply.  A lost claim acknowledgement leaves only the
provisional claim and never applies.  Once the seal has persisted, the
pre-expiry observation is durable evidence: a lost seal acknowledgement may be
recovered and the already committed decision may finish after expiry exactly
once, only when the proof validates and target preconditions still match.  An
already-reviewed exact decision retry is still refused after expiry;
post-expiry reconciliation uses the read-only receipt lookup or authorized
confirmation-audit recovery below.  Revocation ordering is unchanged:
revocation that commits before the credential claim denies the decision, while
a decision committed before a later revocation stands.

### Evidence key, threat model and key lifecycle

The `commit_boundary_proof` attestation is HMAC-SHA256 under a dedicated
authority-held private raw 32-byte evidence key.  Configure it for protected
review serving with `--authority-proposal-evidence-key-file` (or pass
`evidence_key=` to `OpenSearchAggregate` in embedded use).  The key file must
be an operator-provisioned regular file owned by the authority user, mode
`0600` (no group/other rights, one hard link), exactly 32 raw bytes; the server
only reads it, never creates or rewrites it, and never logs its path or
material.  Protected review serving requires this key independently of
OpenSearch authentication: the key is never derived from public
namespace/workspace/index/cluster identity and never falls back to the
OpenSearch storage credential or any other OpenSearch authentication secret.

Threat model: an attacker with read/write access to the candidate/proposal
aggregate index (or full read/write access to mutable OpenSearch storage but
no access to the authority key file, the authority process, or authoritative
reviewer/proposer credentials) cannot construct or modify a valid
`commit_boundary_proof` to authorize an expired or otherwise unapproved
decision, even after observing every public document, mapping, cluster/index
UUID and valid proofs from other decisions.  Such an attacker can delete or
corrupt aggregate rows, which fails closed (no effect) but is a denial of
service.  This mechanism does not protect against capture of the key file, the
authority host/process, a legitimate reviewer credential, or direct authority
mutation privileges.

Key lifecycle: provision a fresh random key before enabling protected review
and keep the same key file across authority restarts so sealed claims remain
verifiable for post-expiry recovery.  Each proof carries a non-secret
`evidence_key_id` fingerprint derived from the configured key; verification
binds it and reports `protected_review_unavailable` when the configured key
does not match the sealed proof.  A missing, unreadable, malformed or
`0o600`-wrong key file fails protected review startup; a runtime key
unavailability, or a persisted proof sealed under a different key id (for
example after key loss or rotation), is reported as
`protected_review_unavailable` and never creates a new claim or authority
effect.  There is no automatic key generation, fallback or rotation: to rotate
or replace a lost key, quiesce new decisions and finish or discard any
outstanding sealed claims first, then provision the new file and restart; old
sealed claims become unverifiable and fail closed, and new decisions use the
new key.  Never place the key in OpenSearch documents or mappings, repository
files, logs, dashboards or test/evidence fixtures.

On a fresh decision the server performs one atomic **decision claim** on the
authenticated reviewer's own credential document: the same document CAS that
stores `protected_grants` and credentials is re-validated (principal,
credential, exact capability, grant expiry) and updated with a monotonically
incremented `protected_review_gate` epoch plus a deterministic decision id.
Revocation, credential revocation, grant expiry and rotation serialize with
this claim in OpenSearch's single-document CAS across processes: revocation
that commits first makes the claim fail (`request_denied`); a claim that
commits first orders the decision before a later revocation.  No process-local
lock and no second read is the decision boundary.

After a successful credential claim the server establishes one **proposal-scoped
durable winning decision** before any authority mutation: an immutable
`proposalclaim-<proposal_id>` aggregate document is created with OpenSearch
_create (create-if-absent), binding the exact proposal revision/hash,
operation, decision, request id, review envelope digest, reviewer principal,
target, expected revision, content/intent digests and rejection reason (when
rejecting) plus the credential gate epoch.  Competing reviewers, approve-vs-
reject races and distinct competing approvals therefore have exactly one
durable winner; every loser returns `conflict` before any target write.  A
reviewer credential claim that failed (revocation first) never writes a
proposal claim, so it cannot poison the proposal.  The approval path performs
this proposal claim inside the apply boundary before the authority mutation;
the rejection path performs it before recording the rejection, and rejections
never call the authority mutation path.

After a successful proposal claim:

- `approve` reconciles or applies the operation once through the authority:
  - `add`: `remember(content, source, category, request_id="proposal-apply:<id>")`
  - `edit`: `correct(target, content, source, expected_revision, actor=reviewer, request_id="proposal-apply:<id>")`
  - `forget`: `forget(target, expected_revision, request_id="proposal-apply:<id>", actor=reviewer)` with its operation receipt
  - Before applying, the authority target is inspected read-only: an exact
    already-applied state (revision 1 add with matching creation digest and
    fields; edit revision expected+1 with matching content/source and exact
    deterministic correction event/actor/digests; forget tombstone matching
    the exact read-only forget receipt) is reconciled without a second write.
    Any other target state is `conflict`; it is never overwritten or repaired.
  - Before any authority mutation can be dispatched, a durable
    `proposaleffect-<proposal_id>` aggregate record atomically CASes
    `reserved` -> `dispatched` (bound to the exact sealed decision, proposal
    revision, operation, target, digests and reviewer).  Only a provably
    never-dispatched `reserved` effect with a not-applied target may first
    apply exactly once; the CAS winner alone may call the authority.  Once
    `dispatched` has been crossed, a missing or not-applied target is
    ambiguous (never applied versus applied then removed/changed) and reports
    `conflict` with zero target or bulk writes.  An exact observed applied
    effect is recorded as `applied_observed` and reconciled read-only; a
    previously observed effect that is now missing or different is never
    recreated or overwritten.
- `reject` changes no memory and never issues a target mutation (no
  remember/correct/forget, bulk or other target write).
- The proposal aggregate is reviewed with the reviewer actor and decision
  `request_id`, storing a content-free `operation_receipt` (contract version,
  operation, proposal id/revision, decision, request id, decision actor,
  envelope/intent/content digests, target, expected/resulting revision,
  `decision_gate_epoch`, `decided_at`) and a recoverable content-free
  `confirmation_intent` committed atomically with that receipt.
- Confirmed decisions append one audit event attributed to the reviewer,
  deduplicated atomically by the immutable decision identity (the audit event
  id is derived from scope, proposal id/revision, decision, request id,
  decision actor, envelope digest and gate epoch).  The adapter reports success
  only after the exact event is read back from the chain and the chain verifies.
  If appending fails or its reply is lost after a committed effect/proposal,
  the decision call fails with an unconfirmed-audit error and the persisted
  intent allows authorized recovery (below).  Exact replay, denials and
  read-only receipt lookups append nothing unless recovery is explicitly
  invoked.
- Interruption after the proposal claim and before apply, or after apply and
  before proposal review commit, leaves the sealed claim, the durable
  `proposaleffect-*` record and the exact deterministic request id.  An exact
  retry by the same decision owner reconciles the claim and completes the
  single effect and review commit (exact read-only identity checks above; no
  authority write when the effect already exists).  Because that sealed
  decision carries a valid pre-expiry authority acknowledgement proof, this
  completion of an interrupted (not yet reviewed) decision is allowed before
  or after preview expiry; a different request id, reviewer, decision,
  confirmations or reason cannot replace the claim or duplicate effects, and
  an exact decision retry after the proposal is already reviewed is still
  refused after expiry.  A provisional claim or a claim without valid
  strictly pre-expiry proof fails closed and never applies.  A retry may
  first-apply only when the effect record is still `reserved` and the exact
  target is not applied (provably never dispatched).  Once dispatch crossed
  (`dispatched`) or an applied effect was observed (`applied_observed`), a
  missing or changed target is ambiguous and fails closed with zero new
  target/bulk writes, including on repeated or concurrent recovery from
  independent processes; a removed or forgotten target is never recreated.
  A new preview cannot bypass the durable claim.

Result: `proposal_id`, `operation`, `decision`/`status` (`approved`/`rejected`),
`target`, `memory_id` (add/edit), `expected_revision`, `revision`,
`proposal_revision`, digests, `review_envelope_sha256`, `operation_receipt`,
`review_event`, `replayed`.  An exact retry with the same envelope, request id
and confirmations while unexpired returns `replayed: true` with no second
mutation, audit event or proposal write.  A fresh request id, another reviewer
or different confirmations/reason is refused with `conflict`.

## Read-only committed receipt lookup

### `memory_proposal_receipt(proposal_id, request_id)`

Requires the separately granted `proposal_receipt` capability (proposer,
reviewer and generic credentials are refused with `request_denied`).  Reads
only the proposal aggregate and its reviewed decision receipt; it never calls
`remember`/`correct`/`forget`, never creates a preview/proposal/receipt, never
appends audit and never reapplies a mutation.  Preview expiry and revocation
of other capabilities do not affect this lookup; the receipt capability itself
must remain active and unexpired.

Returns `{committed: true, read_only: true, proposal_id, request_id,
receipt: {contract_version, operation, proposal_id, proposal_revision,
decision, request_id, decision_actor, review_envelope_sha256, target,
expected_revision, resulting_revision, content_sha256, intent_sha256,
decision_gate_epoch, decided_at}}`.  It never returns memory content, source
text, intent text, rejection reason or other scopes' records; wrong scope,
wrong request id or an uncommitted proposal returns `not_found` uniformly.

### `memory_proposal_confirm(proposal_id, request_id)`

Authorized, idempotent recovery of the single confirmed decision audit from
the `confirmation_intent` persisted with the committed proposal decision.  It
requires the deciding reviewer's own live `proposal_review` capability and
exact `proposal_id`/`request_id`; proposers, other reviewers and the
`proposal_receipt` capability are refused with `request_denied`.  It never
calls `remember`/`correct`/`forget`, never reapplies the operation, never
changes the proposal or receipt, and works before or after preview expiry.

It appends the exact immutable decision-audit event (deduplicated by decision
identity under the audit chain's single-document CAS, preserving chain
integrity, including concurrent independent workers) and confirms success only
after reading back the exact event and verifying the chain.  A lost append
reply after the event committed is therefore recovered without duplication; a
failure before append, a missing/tampered intent or a fake success without
proof returns `conflict` and never reports confirmation.  The read-only
`memory_proposal_receipt` lookup remains separate and never appends audit.

### `candidate_decision_receipt(candidate_id, request_id)`

Same receipt capability and strictly read-only semantics for a committed
protected candidate approve/reject decision.  It returns content-free
candidate id, decision, request id, decision actor, candidate revision, content
digest, deterministic expected authority memory id, decision timestamp and an
`authority_effect` classification of the exact authority target.  It survives
candidate preview expiry, never re-stages/re-promotes/reconciles a candidate,
never appends audit and reveals no candidate content.  `committed` (and
`decision_committed`) means only that the candidate review decision committed;
`receipt.memory_id` is populated only when the exact active revision-1
authority memory matching content/source/category is observed, and
`authority_effect.confirmed`/`state`/`provenance` distinguish verified active
promotion from reserved-not-applied, forgotten, superseded, expired, redacted,
removed/unconfirmed and absent states.  A deterministic memory id is never
reported as effect evidence on its own.

Protected candidate approval commits one sealed
`review-claim-<candidate_id>` durable decision at an authority-observed
pre-expiry acknowledgement boundary before the candidate review transition or
authority promotion.  Interruption before or after the single deterministic
`remember()` promotion is recovered exactly once after preview expiry through
an authorized exact `candidate_review_approve`/`candidate_recover` retry by the
still-live deciding reviewer, without a new credential decision or candidate
review, provided the durable pre-dispatch boundary was never crossed
(`reserved` effect with absent target) or the exact active revision-1 effect is
already observed.  Once dispatch became possible (`dispatched`), a missing
target is ambiguous and stays unconfirmed with zero new target writes,
including on repeated or concurrent recovery from fresh processes.  Recovery
requires durable authority/target provenance and never recreates a forgotten or
removed memory, overwrites a newer revision, or infers success from the
deterministic id; ambiguous state reports `conflict`/unconfirmed.

## Hermes paths

These paths require a separately patched Hermes host. Stock Hermes does not
support protected writes; installing the plugin alone is insufficient.

Both Hermes memory origins (foreground native `memory` tool calls and the
unattended background-review write path) use `PalimpsestMemoryStore` in
`integrations/hermes/plugin/authority_store.py`.  When `memory_health` reports
`protected_review: true` and `proposal_contract:
"opensearch-memory-proposal-v1"`, mutating `add`/`patch`(`replace`)/`remove`
calls do **not** call `memory_remember`/`memory_correct`/`memory_forget`.
Instead the store submits one exact `memory_proposal_submit` using the
proposer write credential with a deterministic, invocation-scoped Hermes request id (write
origin, session ID and tool-call ID) and intent binding the target, exact
revision and content digest. The same host invocation and exact payload can
be redelivered to reconcile a lost submission response while the proposal
is pending, even if a reviewer preview has expired. Identical text in a new
invocation is a new request; do not retry a lost response that way. Calls
without a host invocation ID cannot be safely redelivered and must leave an
interrupted submission unconfirmed. A submission replay is not a reviewer
decision receipt, and the current authority can audit each submission call.
The tool result
carries `proposal_submitted: true`, `applied: false`, `review_required: true`,
`proposal_id`, `proposal_operation`, `proposal_status: "pending"`,
`proposal_revision`, digests and target/expected revision; local entries and
memory files are unchanged. Pending proposals are surfaced in the background
review summary without ordinary write mirroring or local approval staging.
No `MEMORY.md`/`USER.md` fallback is written. The proposer cannot approve or
read a reviewer receipt. An unknown proposal mode or scope fails closed;
healthy unprotected authorities keep their existing guarded write path.

## Limits

- Preview/proposal/decision-claim aggregates, authority memory documents,
  credential documents and audit chain are separate OpenSearch documents.  The
  reviewer credential claim serializes with revocation, and the proposal claim
  is an atomic create-if-absent document so exactly one decision can mutate a
  proposal.  The expiry deadline is enforced at the authority-observed durable
  acknowledgement boundary on the native OpenSearch backend and sealed into the
  claim with an attested `commit_boundary_proof` update; a client timestamp,
  pre-send or ingest time, reservation or unsealed provisional claim is not a
  decision.  A crash or pause before the claim acknowledgement never becomes a
  decision, and a lost claim acknowledgement leaves only an unsealed provisional
  claim that never applies.  Once sealed, the persisted pre-expiry evidence
  permits an exact retry by the same owner to reconcile or apply once, before or
  after expiry, even after a lost seal acknowledgement.  The approval path also
  records a durable `proposaleffect-*` pre-dispatch boundary before any
  `remember`/`correct`/`forget` transport write: only a `reserved` effect with a
  not-applied target may first-apply once, while `dispatched` or
  `applied_observed` with a missing/changed target fails closed without new
  target or bulk writes.  A crash after apply but
  before proposal review commit is reconciled only when the authority document
  exactly matches the proposal's deterministic request id, target, revisions,
  digests and reviewer actor; reconciliation performs no authority write and
  refuses any mismatched state.  Read-only receipt lookup remains separate from
  authorized confirmation-audit recovery; neither reapplies the mutation.
- Confirmation-audit recovery covers explicit `memory_proposal_decide` (add,
  edit, forget, approve and reject) decisions.  Candidate review decisions keep
  their existing receipt/claim contract and are not rewritten by this delta.
- Single-UID authority separation only; anyone with direct index/token access
  can bypass authority checks.
- Requires a fresh protected credential index mapping and dedicated candidate
  index; legacy indexes fail closed.
- Requires a dedicated operator-owned private 32-byte evidence key file for
  protected proposal serving (`--authority-proposal-evidence-key-file`), kept
  outside OpenSearch storage and independent of OpenSearch authentication.
  Missing, inaccessible, malformed or rotated/lost keys fail protected review
  closed (`protected_review_unavailable`); see the key lifecycle section above.
