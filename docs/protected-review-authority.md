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
- `proposal_review`: a separate principal which may call `candidate_review_approve`,
  `candidate_reject`, `candidate_inspect`, `candidate_list` (project scope) and
  `memory_health` only. Approval requires the exact stored statement SHA-256 and
  records the reviewer as the review-event actor; it creates at most one memory.
  The reviewer must differ from the proposal principal.

A principal cannot receive both capabilities. In protected mode generic
read-write credentials (and admins outside credential management) have no
memory/candidate write capability: generic writer approval and all direct
mutation or alternate promotion routes fail before handlers run.

Capabilities are bound to the authority namespace and workspace in
`protected_review_grants`; a credential from another workspace fails
authentication and a grant for another project scope grants nothing.
Revoking either the capability or the credential takes effect on the next call.

## Semantic refusals

Protected refusals are returned as MCP tool errors whose text is exactly the
contract body, e.g. `{"error":"request_denied"}` for a valid credential lacking
the operation capability, `{"error":"conflict"}` for a stale/terminal review,
and `{"error":"not_found"}` for an owner-scoped proposal status not visible to
the caller. Denials happen before proposal lookup or mutation and leave
proposal state and durable memories unchanged.

## Boundary limit

The repository fixtures run the client and authority under the same OS user.
That proves authority-level checks only. It does not establish OS or human
identity isolation: eventual SQLite deployment must also prevent the agent
from writing the database, WAL/SHM and parent directory, broker credentials,
and reviewer/browser state. Same-UID with writable SQLite remains shared-trust.
