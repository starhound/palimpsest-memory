# Reference

<div class="pm-lead">Use this section when you need exact request fields, permissions, configuration boundaries, or maintainer commands—not a first-run walkthrough.</div>

Start with [Getting started](../getting-started.md) for a working setup. Choose a task guide from [Guides](../guides.md); return here when you need to verify a contract or find the exact operation.

[Find an operation by name, argument or permission →](operations.md){ .md-button .md-button--primary }

[Capability matrix](../capabilities.md) · [Scale and limits](../limits.md) · [Glossary](../glossary.md)

## Client contracts

- **Calling the engine:** [HTTP and Python entry points](../api.md) explain request shapes, scope boundaries, and refusals.
- **Finding exact operation fields:** use the [operation catalog](operations.md). It is generated reference data, not a tutorial or a guarantee that each transport exposes every operation.
- **Using OpenSearch authority:** check [its MCP contract](../api.md#mcp-discovery-and-opensearch-authority); it is a separate, narrower service, not full SQLite Service parity.
- **Connecting an agent:** follow [agent setup](../agents.md) for stdio, Hermes discovery, credential binding, and optional context hooks.

### How to read the operation catalog

The catalog is generated from `contracts/operations.py` and `contracts/knowledge.py`; execution and audit policies are bound in `contracts/execution.py` and enforced by `palimpsest/service.py`. `ALIASES` lists compatibility names. **Principal required** is operation metadata, not permission to call a remote route anonymously. **Mutating** controls admission and audit classification: some logical reads can use the mutation lane, while classified reads may still create audit or derived state. **Replay** is operation-specific, not blanket exactly-once behavior. Reuse the original request ID and payload only when the contract supports it; inspect receipts after an unknown outcome.

The catalog also includes operations unavailable on some surfaces. `backup`/`restore` are disabled compatibility commands; use the recovery drill. `purge_expired` is not the supported retention purge, and source authorization secrets use dedicated routes. Confirm availability in the [transport map](../api.md#transport-and-support-map), the handler, and the deployed MCP tool list.

## Find an operation by task

Choose the task first; follow the linked guide for workflow and use the catalog for exact fields. These are SQLite Service examples unless stated otherwise.

| If you need to… | Start here |
| --- | --- |
| Search, paginate a stable result set, or assemble bounded context | [Retrieval guide](../retrieval.md); `search`, `search_hybrid`, `search_page`, `context_packet` |
| Capture, review, correct, or forget a claim | [Memory lifecycle](../memory.md) and [retention limits](../recovery.md#deletion-limits); `remember`, `ingest_turn`, `candidate_*`, `correct`, `forget`, `retention_*` |
| Check why evidence is excluded or review policy | [Retrieval and policy](../retrieval.md), [policy rollback](../retrieval-policy-rollback.md); `provenance_*`, `stale_*`, `conflict_*`, `evidence_*`, `retrieval_diagnostics` |
| Inspect records, representations, or activity | [Workspace UI](../local-ui.md), [graph activity](../graph-activity.md); `list_facts`, `inspect`, `brain_map`, `memory_representations` |
| Continue work across sessions or hand off a task | [Sessions](../sessions.md), [handoff validation](../handoff-validation.md); `session_*`, `working_memory_*`, `workflow_*`, `prospective_*` |
| Search connected documents or propose sourced memories | [Sources](../sources.md), [source setup](../source-connections.md); `source_*`, `knowledge_status` |
| Index a repository or retrieve code context | [Code intelligence](../coding.md); `code_*` |
| Inspect or change operator settings and access | [Operations](../operations.md#diagnostics-and-telemetry), [security](../security.md), [settings API](../api.md#administrative-settings); `health`, `audit_*`, `credential_*`, `engine_settings_*` |
| Understand native BSC recall versus derived projections | [Engine techniques](../engine-techniques.md); `bsc_*_recall` and `bsc_*projection*` |

## Maintainer entry points outside the catalog

Use these when the task is local operator or release work; they are not substitutes for the authenticated service contract.

| Task | Entry point |
| --- | --- |
| Install, inspect, or remove a client | `palimpsest install`, `doctor`, `uninstall`; see `palimpsest/installer.py`. `palimpsest-cli --help` lists the local SQLite subset. |
| Inspect local service mode or diagnostics | `palimpsest-cli service-mode-read`, `service-mode-configure`, `operator-bundle`, `opensearch-drift-audit`, `retrieval-diagnostics`; see [operations](../operations.md). |
| Rehearse recovery or migration | `python -m palimpsest.recovery_drill`; see [recovery](../recovery.md) for the separation between diagnostics, validated copies, and cutover. |
| Change backend or maintain a projection | `python -m palimpsest.backend_projection` and `python -m palimpsest.backend_lifecycle`; see [projection](../backend-projection.md) and [backend switching](../backend-switching.md). |
| Verify a synthetic snapshot or release | See [snapshot verification](../snapshot-verification.md), [deployment](../deployment.md), and [development](../development.md). A verification pass is not deployment authorization. |

## Optional search and vector backends

Choose the reference by the decision at hand: [backend overview](../backends.md) first for selection, then one focused page.

| Question | Reference |
| --- | --- |
| What validates vectors? | [Vector validation](../vector-validation.md) |
| How do I write derived records explicitly? | [Projection](../backend-projection.md) |
| What does a restart-scoped switch establish? | [Switching and parity](../backend-switching.md) |
| What prevents unsafe vendor setup? | [Vendor safeguards](../vendor-safeguards.md) |
| Which vendor path applies? | [MongoDB](../mongodb.md) · [Weaviate](../weaviate.md) |

## Development

For contribution workflow, local checks, and generated references, see [Development](../development.md). For what has actually been accepted or measured, use [Evidence](../evidence.md); a documented contract alone is not a test or deployment receipt.
