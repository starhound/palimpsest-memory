# Protected review on the SQLite MCP authority (opt-in)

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
  reviewer as the review-event actor; it creates at most one memory. The
  reviewer must differ from the proposal principal.

A principal cannot receive both capabilities. In protected mode generic
read-write credentials (and admins outside credential management) have no
memory/candidate write capability: generic writer approval and all direct
mutation or alternate promotion routes fail before handlers run.

Capabilities are bound to the authority namespace and workspace in
`protected_review_grants`; a credential from another workspace fails
authentication and a grant for another project scope grants nothing. Both the
reviewer's cached `Principal` and the live grant are checked: the decision
write transaction re-reads the active principal, credential and grant, so a
revocation committed after the request authenticated (or after a stale
`Principal` snapshot was loaded) wins and returns `request_denied` before any
proposal lookup or mutation.

## Exact review consent

`candidate_review_preview` returns one immutable, server-owned review envelope:

- `version`, `candidate_id`, `revision` (server digest of reviewed proposal
  identity/metadata), `statement_sha256`, `content_hash`,
  `receipt_content_hash`, `source_turn_id`, `writer` identity (proposal and
  source actor), `namespace`, `workspace`, `scope`, `claim_type`,
  `metadata.source`, `metadata.category`, wall-clock `expires_at`, and
  `review_envelope_sha256`.

The preview record is immutable in `candidate_review_previews` and expires
after 300 seconds. In protected mode `candidate_review_approve` requires
`review_envelope_sha256` (and accepts `expected_revision`). Inside the same
serialized decision transaction it verifies the live reviewer grant, the
preview record and digest, all trusted server-side envelope fields against the
current proposal/source receipt, the preview and candidate `expires_at`
against the wall clock, the confirmed statement SHA-256, and any
reviewer-supplied `source`/`category` against the previewed metadata. Stale
revisions, revised metadata, changed writer/source identity or scope, an
expired preview, a wrong envelope digest, or mismatched source/category are
refused with `conflict` and leave proposal state and durable memory unchanged.

## Semantic refusals

Protected refusals are returned as MCP tool errors whose text is exactly the
contract body, e.g. `{"error":"request_denied"}` for a valid credential lacking
the operation capability or a revoked reviewer grant, `{"error":"conflict"}`
for a stale/expired/mismatched review envelope or terminal review, and
`{"error":"not_found"}` for an owner-scoped proposal status not visible to the
caller. Denials happen before proposal mutation and leave proposal state and
durable memories unchanged.

## Legacy behavior

Outside protected mode the legacy shared-trust contract is unchanged: generic
read-write credentials submit and approve proposals, `candidate_review_approve`
continues to accept the historical candidate-id + statement-SHA contract
without a review envelope, and `candidate_review_preview` is an additive
read-only tool. Legacy success/replay/audit behavior and error classes remain
as characterized by the existing non-protected tests.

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
has no separate service identity (including this experimental workspace) the
test fails against the same-user layout and reports **not deployed here**; it
never passes by simulation. Same-UID with writable SQLite remains shared-trust.
