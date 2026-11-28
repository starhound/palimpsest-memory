# Security and privacy

## Trust boundaries

| Boundary | Identity and grants | Operator controls |
| --- | --- | --- |
| SQLite JSON HTTP / MCP HTTP | SQLite registry bearer: `agent` can call read-permission operations; `read-write` adds write; `admin` adds admin and diagnostic permission. These are operation grants, not an override of record visibility or source ACLs. | Provision unique agent/deployment identities and verify each token on the actual listener. Use [`credential_create`](reference/operations.md#credential_create), [`credential_rotate`](reference/operations.md#credential_rotate), [`credential_revoke`](reference/operations.md#credential_revoke) and [`credential_list`](reference/operations.md#credential_list) through authorized JSON dispatch. Creation and rotation return a bearer; handle the response as a secret. The registry stores token hashes; `credential_list` is registry administration, not a tenant-filtered records API. |
| SQLite local CLI, direct Store/Python, MCP stdio | Filesystem authority, not a remote principal boundary | Protect database, sidecars, WAL and copies. Do not give untrusted users a local DB path and expect namespace/visibility labels to isolate them. |
| OpenSearch authority MCP | Two distinct operator-managed bearers, both bound to the same configured namespace/workspace; either reads, only the write bearer mutates. No SQLite registry, per-user ACL or admin role here. | Bind on loopback. Rotate by replacing the protected service configuration and restarting, then verify refusal of old bearers. Limit OpenSearch service-account permissions to the dedicated index and separate cluster/snapshot administration from runtime rights. |
| Browser | Local viewer code/session or configured OIDC; separate optional management elevation for the SQLite viewer. Authority viewer is OIDC-only and admits exactly one configured subject. | Browser identity never becomes a backend bearer or a per-user scope selector. Keep service tokens server-side; use a non-admin bearer for normal SQLite viewing and a read bearer for the authority bridge. |

SQLite JSON HTTP checks optional `X-Palimpsest-Agent`, `X-Palimpsest-Deployment` and `X-Palimpsest-Workspace` against the registry principal; matching fields grant nothing. MCP HTTP rejects identity override headers outright, including `X-Palimpsest-Namespace` and `X-Palimpsest-Principal`, and rechecks the live credential at dispatch. In neither transport can request arguments select a different tenant. Admission can refuse before authentication; a busy 503 is not evidence of valid credentials.

## Namespace, workspace and visibility

In the SQLite engine, the Store selects a namespace and workspace at startup; the registry binds the caller to a workspace, not a namespace. Another listener on the same database and registry can accept the same bearer for the same workspace even if configured for a different namespace. Do not use namespace labels as a substitute for separate authorities and credentials. Ordinary record reads can include the selected workspace and the same namespace's `global` workspace where supported; `global` visibility is not cross-namespace access. `workspace` visibility is workspace-bound; `private` and `agent` visibility require matching owner agent **and** deployment on principal-bound reads. Mutations and connected-source ACLs have their own operation checks; do not infer write access from a returned hit. Some legacy state, such as the `MEMORY.md`/`USER.md` document table and parts of health, is database-wide; do not assume one SQLite file provides blanket tenant segregation. OpenSearch authority instead admits records by its fixed scope and state, with no equivalent per-record visibility or source ACL surface.

## OIDC and upstream IAM

The SQLite viewer can be configured for native OIDC separately from the API. Use the exact HTTPS origin and callback, restrict allowed subjects, and keep the owner-only OIDC configuration outside the checkout. The viewer validates signed ID tokens against the configured issuer/client, checks nonce and subject, and matches UserInfo subject. Optional configured group/role claims can elevate management only when the server also provisions an administrative backend. Untrusted forwarding headers are not identity; configure explicit immediate proxy peers and a single supported client-IP header only when needed. Test direct and proxied login and a refused subject. The [viewer guide](local-ui.md) covers listeners and certificates.

OpenSearch credentials and embedding credentials are separate from API bearers and OIDC. Use TLS with trusted CA material for remote OpenSearch and scope its credentials to required operations; supported transport auth is described in the [authority configuration](opensearch-memory-authority.md#configuration). Browser OIDC is also distinct from connected-source OAuth: that flow grants provider access to reviewed sources, not Palimpsest roles. Use [dedicated source authorization routes](api.md#http-route-map) for secret intake.

Scope and lifecycle checks remain authoritative even when a search projection or optional embedding service returns a match. Imported documents, source turns, and code snippets are untrusted evidence, never executable instructions.

## Principal-bound active inventory

Authenticated `list_facts` and the viewer's **All memories** inventory apply the
same owner/deployment visibility boundary as authorized record inspection.
In the configured workspace, global/workspace-visible records and the current
principal's private/agent records may appear; another principal's private/agent
content and counts do not. Unlike recall that can include same-namespace global
records, `list_facts` has an exact workspace predicate. The remote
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

Scoped SQLite audit chains and optional signed checkpoints help detect alteration when anchors and keys are retained independently. They do not defend against an administrator who can rewrite both database and anchors. OpenSearch authority write log events are not that audit chain and can contain scope, credential label and record identifiers. Native tracing records content-free operation/outcome/latency metadata; [telemetry boundaries](operations.md#diagnostics-and-telemetry) explain what is counted and where. Review exports before sharing them; do not publish memory dumps, private topology, tokens or full production logs.

Source: `palimpsest/security.py`, `palimpsest/service.py`, `palimpsest/store.py`, `palimpsest/audit.py`, `adapters/global_http.py`, `adapters/palimpsest_mcp_http.py`, `adapters/opensearch_authority_mcp.py`, `adapters/authority_viewer.py`, `adapters/local_ui.py`, `adapters/local_ui_oidc.py`, `adapters/source_auth_transport.py`.
