# Security and privacy

## Trust boundaries

Remote credentials determine agent/deployment/workspace membership and read/write/admin permissions. Credential lifecycle operations support creation, rotation, revocation, and inspection. Local CLI, direct Python Store access, and MCP stdio are trusted filesystem interfaces, not tenant isolation from the machine administrator.

Scope and lifecycle checks remain authoritative even when a search projection or optional embedding service returns a match. Imported documents, source turns, and code snippets are untrusted evidence, never executable instructions.

## Principal-bound active inventory

Authenticated `list_facts` and the viewer's **All memories** inventory apply the
same owner/deployment visibility boundary as authorized record inspection.
Global/workspace records and the current principal's private/agent records may
appear; another principal's private/agent content and counts do not. The remote
caller cannot choose the inventory principal or workspace. A role alone, including
admin, does not override private-record ownership in this operation.

This is an inspection population, not a retrieval population: authorized active
legacy or stale records can remain reviewable even when recall excludes them.
Deleted records and canaries remain excluded. The viewer's documented ten-second
inventory snapshot cache is unchanged; labels are not continuous live telemetry.

Trusted local Python `Store.list_facts()` without a principal remains a complete
namespace/workspace export for existing filesystem workflows. Use
`Store.list_facts(principal=principal)` for an explicit visibility-filtered local
inspection. Local filesystem access is not a tenant security boundary. This fix
is specific to active inventory; it does not certify all aggregate operations or
refresh an already-running deployed service.

The execution-policy regression guard asserts the complete principal-bound
inventory contract and permits only its reviewed principal-forwarding delta
against the frozen release fingerprint. Adjacent routing and audit policies
remain fingerprinted; mutation checks reject a missing principal and other
policy drift. This is contract coverage, not proof of production activation.

## Capture and secrets

Redaction precedes source persistence. Detected sensitive input can quarantine the complete turn rather than retain surrounding fragments; rejected secret-bearing turns produce no candidates. Policy/version outcomes are inspectable without secret previews. Redaction is conservative and can have false positives; it is not a substitute for keeping credentials out of conversations.

Capture consent is scoped and checked across proposal, review, and processing. Pausing/revoking capture does not imply historical erasure. Immutable receipts may retain evidence commitments; hashes and HMACs are not encryption.

## Provenance and freshness

Evidence hashes establish binding, not truth or authority. Revalidation must match stored evidence. Unsupported, stale, deleted, conflicting, or permanently excluded material must not be revived through a helper, vector index, or manual policy shortcut.

## Audit and diagnostics

Scoped audit chains and optional signed checkpoints help detect alteration when anchors and keys are retained independently. They do not defend against an administrator who can rewrite both database and anchors. Native tracing records content-free operation/outcome/latency metadata; review diagnostics before exporting them. Do not publish memory dumps, private topology, tokens, or full production logs in benchmark artifacts.
