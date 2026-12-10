# Reference

Exact contracts and advanced configuration. For a first working example use [Start](../getting-started.md); for a task use [Guides](../guides.md).

## Client contracts

- **[HTTP and Python entry points](../api.md)** — request/response shape, scope boundaries and refusal behavior.
- **[Operation catalog](operations.md)** — generated arguments, permissions and replay support. It is a lookup table, not a tutorial or a promise that every transport exposes every operation.
- **[OpenSearch authority tools](../api.md#mcp-discovery-and-opensearch-authority)** — the separate OpenSearch contract. No full SQLite Service parity.
- **[Agent setup and provider contracts](../agents.md)** — stdio installer, Hermes tool discovery, credential binding and optional native context hooks. See `palimpsest/installer.py`, `palimpsest/client_setup.py`, `adapters/hermes.py` and `adapters/hermes_runtime_hooks.py`.

### How to read the operation catalog

The generated file is kept byte-for-byte in sync with `scripts/generate_docs_reference.py`. Registry metadata comes from `contracts/operations.py` and `contracts/knowledge.py`; execution and audit policies are bound in `contracts/execution.py` and enforced by `palimpsest/service.py`. See `ALIASES` in `contracts/operations.py` for compatibility names. The **principal required** column is operation metadata, not permission to use a remote route anonymously. **Mutating** is also an admission classification; an operation classified as a read can still create audit or derived state. Conversely, a logical read such as `context_packet` uses the mutation dispatch lane. **Replay** means an operation-specific contract, not blanket exactly-once behavior. Reuse the original request ID and payload only where supported; inspect receipts on unknown outcomes.

Not all catalog entries are usable everywhere: `backup`/`restore` are disabled compatibility commands; use the recovery drill. `purge_expired` is not the supported retention purge, and source authorization secret material uses dedicated routes. Inspect the [transport and route map](../api.md#transport-and-support-map), the exact handler and the deployed MCP tool list for availability and validation.

## Find an operation by task

| Need | SQLite Service examples and their workflow |
| --- | --- |
| Recall, cursor-bound pagination and bounded context | [`search`](operations.md#search), [`search_hybrid`](operations.md#search_hybrid), [`search_page`](operations.md#search_page), [`context_packet`](operations.md#context_packet), `inspect_context`, `temporal_normalize`, `search_capabilities`, `retrieval_attribution` and feedback. [Retrieval guide](../retrieval.md); `palimpsest/search_pagination.py`, `palimpsest/retrieval.py`, `palimpsest/service.py`. |
| Write, review, correct, forget | [`remember`](operations.md#remember), [`ingest_turn`](operations.md#ingest_turn), `candidate_*`, `capture_consent_*`, `correct`, `correction_*`, `forget`, `forget_cleanup_process`, `retention_*`. [Memory lifecycle](../memory.md), [retention](../recovery.md#deletion-limits); `palimpsest/store.py`, `palimpsest/retention.py`, `palimpsest/capture_consent.py`. |
| Inspect evidence, resolve conflicts or revise policy | `provenance_*`, `stale_*`, `conflict_*`, `evidence_*`, `entity_identity_*`, `freshness_policy_*`, `retrieval_policy_*`, `retrieval_diagnostics`. [Retrieval and policy review](../retrieval.md), [rollback](../retrieval-policy-rollback.md); `palimpsest/service.py`, `palimpsest/freshness_impact.py`, `palimpsest/retrieval_policy_rollback.py`. |
| Distinguish BSC recall from derived state maintenance | `bsc_sequence_recall`, `bsc_association_recall`, low-level `bsc_put_*`/`bsc_query_*`, and `bsc_*projection*` lifecycle. [Engine techniques](../engine-techniques.md); `palimpsest/bsc_sequence.py`, `palimpsest/bsc_association.py`, `palimpsest/bsc_projection.py`. |
| Inspect the workspace or activity | `list_facts`, `inspect`, `brain_map`, `memory_representations`, `lifecycle_summary`; dedicated graph and collection activity routes. [Workspace UI](../local-ui.md), [activity](../graph-activity.md); `adapters/local_ui.py`, `palimpsest/graph_activity.py`. |
| Sessions, tasks, handoffs and agent feedback | `session_*`, `working_memory_*`, `workflow_*`, `prospective_*`, `document`, `doc_sync`, `outcome_feedback`, `usefulness_feedback`. [Sessions](../sessions.md), [handoff verification](../handoff-validation.md), [autonomous-loop receipts](../autonomous-loop.md); `palimpsest/session_handoff.py`, `palimpsest/store.py`, `palimpsest/autonomous_loop.py`. |
| Source connections, document RAG and reviewed promotion | `source_*`, `knowledge_status`, plus separate OAuth secret endpoints. [Sources](../sources.md), [provider setup](../source-connections.md); `contracts/knowledge.py`, `palimpsest/knowledge_service.py`, `adapters/source_auth_transport.py`. |
| Repository registration/indexing and evidence | `code_*` operations: reviewed registration and paths, refresh, search, graph and task context. [Code intelligence](../coding.md); `palimpsest/code_index.py`, `palimpsest/repository_registration.py`, `palimpsest/coding.py`. |
| Operator inspection and administrative changes | `health`, `research_health`, `trace_status`, `lifecycle_integrity`, `maintenance_report`, `audit_*`, `credential_*`, `engine_settings_*`, `native_tls_inspect`. [Diagnostics](../operations.md#diagnostics-and-telemetry), [IAM](../security.md), [settings surfaces](../api.md#administrative-settings). |

## Maintainer entry points outside the catalog

| Task | Entry point and limit |
| --- | --- |
| Start, inspect or uninstall a client | `palimpsest install`, `doctor`, `uninstall` (`palimpsest/installer.py`). An optional probe is not model-task evidence. `palimpsest-cli --help` enumerates the SQLite local subset (`palimpsest/cli.py`). |
| Operator control and diagnostics | `service-mode-read`, `service-mode-configure`, `operator-bundle`, `opensearch-drift-audit`, `retrieval-diagnostics` under `palimpsest-cli`; see [operations](../operations.md) and [degraded mode](../degraded-read-only-mode.md). `palimpsest-audit keygen/checkpoint/verify` (`palimpsest/audit_cli.py`) handles independently retained audit evidence. |
| Recovery and migration | `python -m palimpsest.recovery_drill`, `scripts/compare_recovery_state.py`, `python -m palimpsest.legacy_schema_preflight`, `python -m palimpsest.legacy_migration`; [recovery](../recovery.md) separates diagnostics, validated copies and writer cutover. |
| Projection and backend change | `python -m palimpsest.backend_projection` and `python -m palimpsest.backend_lifecycle`; see [projection](../backend-projection.md) and [parity](../backend-switching.md). `scripts/inspect_bsc_bindings.py` and `scripts/reconcile_bsc_bindings.py` are distinct local maintenance workflows, not authority migration or permission to auto-approve evidence. |
| Connected-source helper and loop runner | `palimpsest-source-connect` (`palimpsest/source_connect_cli.py`) uses a dashboard pairing flow; `palimpsest-loop` (`palimpsest/autonomous_loop.py`) is a bounded receipt workflow, not an unrestricted background execution grant. |
| Synthetic evidence and release checks | `scripts/snapshot_corpus.py`, `python -m palimpsest.corpus_snapshot`, `scripts/run_discovery.py`, `palimpsest-deployment-plan` (`palimpsest/deployment_plan.py`), `scripts/check_release_contract.py` and `scripts/verify_release_promotion.py`. [Deployment](../deployment.md), [snapshot verification](../snapshot-verification.md), [development](../development.md). Verification is not deployment authorization. |

## Optional search and vector backends

Read [the backend overview](../backends.md) first. Then choose the specific question:

| Question | Reference |
| --- | --- |
| What validates vectors? | [Vector validation](../vector-validation.md) |
| How are derived records written explicitly? | [Projection](../backend-projection.md) |
| What does a restart-scoped switch prove? | [Switching and parity](../backend-switching.md) |
| What refuses unsafe vendor setup? | [Vendor safeguards](../vendor-safeguards.md) |
| How is MongoDB integrated? | [MongoDB](../mongodb.md) |
| How is Weaviate integrated? | [Weaviate](../weaviate.md) |

## Development

[Contributing and building the docs](../development.md) covers local development, verification and generated references. A reference page describes a contract; [Evidence](../evidence.md) describes the acceptance actually observed.
