# Implementation internals

Find the code responsible for dispatch, audit events and generated adapters.

## Implementation ownership { #implementation-ownership }

The operation registry now carries execution owner, handler, principal forwarding,
result envelope, and audit ownership separately from the public replay flag.
`Service` retains explicit workflows where security and transaction sequencing
matter; simple dispatch routes consume the reviewed metadata. A newly registered
operation without reviewed routing ownership is refused during registry setup.

Candidate review owns its successful audit event inside its promotion transaction.
An outer Service wrapper must not append another successful event on first use or
replay. Authenticated reconsolidation derives its actor from the server principal;
the legacy `actor` argument is not remote authority.

CodeIndex writes join `Store.unit_of_work()`; reads use `read_connection()`.
Schema initialization executes individual complete SQLite statements rather than
`executescript`, which can implicitly commit a caller's transaction. Nested units
use savepoints, so an outer rollback also rolls back code-index writes.


## Adapter generation versus runtime behavior { #adapter-generation-versus-runtime-behavior }

Sixty-two simple MCP wrappers are generated from reviewed presentation signatures
and canonical operation metadata. All 122 public MCP schemas retain their existing
signatures, defaults, descriptions, and annotations. Complex routes remain explicit.
Run `python scripts/generate_mcp_tools.py --check` to detect generated drift.

Offline context-budget and delivery experiments live in
`adapters/context_reference.py`, with compatibility imports from `context_schema`.
They are not production prompt-delivery or budget-enforcement guarantees.

[← Architecture](architecture.md) · [Next: Consistency and failure guarantees →](architecture-consistency.md)
