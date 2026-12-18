# Protected review on the SQLite MCP authority (opt-in)

OpenSearch authority now has a separate opt-in protected-review contract; see
[OpenSearch protected review](opensearch-protected-review.md).

By default the SQLite MCP authority keeps the legacy shared-trust contract: a
read-write credential can submit a proposal and approve it directly. Protected
review is explicit opt-in for the MCP HTTP process via
`--protected-review` or `PALIMPSEST_PROTECTED_REVIEW=1|true|yes|on`.

## Principals and capabilities

Protected credentials are provisioned with `CredentialRegistry.provision_protected`:

- `proposal_submit`: may call `candidate_propose_batch`, `candidate_inspect`,
  `candidate_list` (owner-scoped) and `memory_health` only. It has no generic
  writer or memory-read capability; other proposal/promotion paths are denied.
- `proposal_review`: a separate principal which may call
  `candidate_review_preview`, `candidate_review_approve`, `candidate_reject`,
  `candidate_inspect`, `candidate_list` (project scope) and `memory_health`
  only. Approval requires the exact stored statement SHA-256 and records the
  reviewer as the review-event actor; it creates at most one memory. Rejection
  requires the exact current reviewed envelope and records immutable reviewer
  attribution. The reviewer must differ from the proposal principal.

A principal cannot receive both capabilities. In protected mode generic
read-write credentials (and admins outside credential management) have no
memory/candidate write capability: generic writer approval and all direct
mutation or alternate promotion routes fail before handlers run.

Capabilities are bound to the authority namespace and workspace in
`protected_review_grants`; a credential from another workspace fails
authentication and a grant for another project scope grants nothing. The
`protected_review_grants` table is created only when a Service starts in
protected review mode, so legacy (including 0.19) startup schema evidence and
the pinned migration layout are unchanged unless protected mode is opted in.
Both the reviewer's cached `Principal` and the live grant are checked: the
preview and decision write transactions re-read the active principal,
credential and grant, so a revocation committed after the request
authenticated (or after a stale `Principal` snapshot was loaded) wins and
returns `request_denied` before any proposal lookup or mutation.

## Preview classification and exact review consent

`candidate_review_preview` is classified as a **write** operation (mutation
classification **true**, MCP `readOnlyHint: false`), because protected
preparation persists the server-owned review envelope. In protected mode it
requires the live `proposal_review` grant and returns one immutable,
server-owned review envelope:

- `version`, `candidate_id`, `revision` (server digest of reviewed proposal
  identity/metadata), `statement_sha256`, `content_hash`,
  `receipt_content_hash`, `source_turn_id`, `writer` identity (proposal and
  source actor), `namespace`, `workspace`, `scope`, `claim_type`,
  `metadata.source`, `metadata.category`, wall-clock `expires_at`, and
  `review_envelope_sha256`.

The preview record is immutable in `candidate_review_previews` and expires
after 300 seconds. In protected mode `candidate_review_approve` and
`candidate_reject` both require `review_envelope_sha256` (and accept
`expected_revision`). Inside the same serialized decision transaction each
verifies the live reviewer grant, the preview record and digest, all trusted
server-side envelope fields against the current proposal/source receipt, the
preview and candidate `expires_at` against the wall clock, and the confirmed
statement SHA-256 (approval) or rejection transition/attribution (rejection).

For approval, reviewer-supplied `source`/`category` must match the previewed
metadata. Stale revisions, revised metadata, changed writer/source identity or
scope, an expired preview, a wrong envelope digest, or mismatched
source/category are refused with `conflict` and leave proposal state and
durable memory unchanged. Approval is the only protected promotion path and
creates at most one memory and one immutable review event.

For rejection, the pending transition is allowed only under the exact current
envelope and expiry, and records an immutable `candidate_review_rejections`
event containing the reviewer actor, principal ID, credential ID, reviewed
statement/envelope digest, revision and reason. The event is protected by
immutable update/delete/replace triggers. Rejection never promotes, deletes a
memory or rewrites source evidence. Stale, expired, missing or another
reviewer's envelope is refused with `conflict` and leaves domain state
unchanged.

## Replay semantics

Approval and protected rejection return immutable event IDs
(`review_event.id` / `rejection_event.id`); that ID, never HTTP success or a
response flag, is the decision identity.

- An exact retry with the same `request_id` and identical payload returns the
  cached original response. Its `replayed` field stays `false` because it is
  the cached body, not a freshness signal; the event ID is identical and no new
  decision, memory, promotion or event is created.
- A fresh repeat without a matching `request_id` that observes the already
  terminal decision returns `replayed: true` with the same immutable event ID
  and adds no durable state.
- A different payload under an already-used `request_id`, or a different
  terminal reason, is refused without changing state.
- Envelope expiry and current-revision checks run before replay, so an expired
  reviewed envelope cannot be reused even for a retry.

## Semantic refusals

Protected refusals are returned as MCP tool errors whose text is exactly the
contract body, e.g. `{"error":"request_denied"}` for a valid credential lacking
the operation capability or a revoked reviewer grant, `{"error":"conflict"}`
for a stale/expired/mismatched review envelope or terminal review, and
`{"error":"not_found"}` for an owner-scoped proposal status not visible to the
caller. Denials happen before proposal mutation and leave proposal state and
durable memories unchanged.

## Legacy behavior

Outside protected mode the legacy shared-trust contract is otherwise unchanged:
generic read-write credentials submit and approve proposals and
`candidate_review_approve` continues to accept the historical candidate-id +
statement-SHA contract without a review envelope. Because the shared operation
`candidate_review_preview` is classified as a write operation for protected
preparation, legacy callers require a write-capable credential; a read-only
role is refused. Legacy preview itself is non-persisting: it computes the
envelope in a validated read transaction and writes no preview row, schema or
other state. Legacy `candidate_reject` keeps its historical behavior and does
not require a review envelope. Legacy success/replay/audit behavior and error
classes remain as characterized by the existing non-protected tests.

## Deployment boundary and separate-identity gate

The repository fixtures run the client and authority under the same OS user.
That proves authority-level checks only. It does not establish OS or human
identity isolation: a same-UID agent with writable SQLite can bypass every
authority check by editing the database or reading credentials.

The deployment gate test (`tests.test_separate_identity_deployment`) runs as
the agent's actual OS identity, attempts real file opens, and requires:

- the authority root and `authority.sqlite3` plus `-wal`/`-shm` sidecars are
  owned by a distinct service OS identity and not writable by the agent UID;
- reviewer and broker credential files are owned by that service identity,
  mode `0600` (or a protected key store), and not readable by the agent;
- `candidate_review_approve` with the agent's real credential returns
  `{"error":"request_denied"}`.

Configure the live gate with `PALIMPSEST_SEPARATE_IDENTITY_ROOT`,
`PALIMPSEST_SEPARATE_IDENTITY_SERVICE_USER`,
`PALIMPSEST_SEPARATE_IDENTITY_ENDPOINT` and
`PALIMPSEST_SEPARATE_IDENTITY_AGENT_TOKEN` plus optional
`PALIMPSEST_REVIEWER_TOKEN_FILE`/`PALIMPSEST_BROKER_TOKEN_FILE`. On a host that
has no separate service identity the test builds a disposable same-user layout
and **passes by proving refusal**: the gate must report the agent UID can write
the authority directory/database and read the synthetic reviewer credentials,
and the authority must still deny the agent credential with `request_denied`.
This is an intentional negative check; it is never skipped, xfailed or treated
as an isolation pass.

The positive acceptance gate is the `protected-deployment-isolation` GitHub
Actions job in `Pull request checks` (runs on `ubuntu-latest`, root only inside
the disposable runner). It builds synthetic temporary agent and reviewer OS
identities, a disposable protected-mode SQLite MCP authority, and synthetic
credential files, then asserts the supported two-identity layout works:

1. the temporary agent identity's actual write attempts against the authority
   directory, `authority.sqlite3`, its `-wal`/`-shm` sidecars and SQLite, plus
   reads of reviewer/broker credential files, are denied;
2. the agent's own `proposal_submit` credential is rejected with
   `request_denied` on approval of the exact current preview;
3. the temporary reviewer approves that exact current preview once and the
   memory becomes searchable; a second approval follows replay semantics and
   creates no second durable memory;
4. revoking the reviewer grant prevents subsequent approve/reject/preview
   decisions;
5. teardown (with trap/finally cleanup on failure) removes both temporary
   identities, their groups, every synthetic database/credential file and any
   synthetic process, and verifies nothing remains.

The CI job proves the supported layout works with synthetic data; it does not
assert that any host (including a developer machine) is configured that way,
and it never creates or modifies accounts or permissions on a developer host.
Same-UID with writable SQLite remains shared-trust.
