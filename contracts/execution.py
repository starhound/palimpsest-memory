"""Reviewed execution policy. No engine imports, public schema or database changes.

Operation records carry this policy; adapter/replay flags are a separate contract.
Special service routes retain explicit transactional workflows rather than hiding
security transitions behind arbitrary callbacks. Routing-only groups below have
no independent authorization or audit policy.
"""

from dataclasses import replace

from .knowledge import ALL as KNOWLEDGE_OPERATIONS
from .knowledge import ATOMIC_WRITES as KNOWLEDGE_ATOMIC_WRITES
from .knowledge import CONNECTOR_WRITES as KNOWLEDGE_CONNECTOR_WRITES

IMPROVEMENTS = frozenset(
    [
        "prospective_add",
        "prospective_list",
        "prospective_update",
        "evidence_append",
        "evidence_list",
        "evidence_verify",
        "intent_route",
        "retrieval_attribution",
        "attribution_feedback",
        "usefulness_feedback",
        "context_packet",
        "workflow_create",
        "workflow_list",
    ]
)
RESEARCH = frozenset(
    [
        "consolidate",
        "set_uncertainty",
        "get_uncertainty",
        "reconsolidate",
        "graph_walk",
        "enqueue_clarification",
        "clarifications",
        "embedding_search",
        "merge_agents",
        "redact",
        "set_retention",
        "purge_expired",
        "research_health",
        "clarification_answer",
        "clarification_resolve",
        "clarification_defer",
        "clarification_reopen",
        "learning_feedback",
        "reconsolidation_events",
        "learning_summary",
        "inspect_context",
        "forget_cleanup_process",
    ]
)
CODE = {
    "code_link_memory": "link_memory",
    "code_memory_links": "code_memory_links",
    "code_repository_unregister_preview": "preview_unregister_repository",
    "code_index_repository": "index_repository",
    "code_revision_snapshots": "revision_snapshots",
    "code_revision_compare": "revision_compare",
    "code_architecture_preview": "architecture_preview",
    "code_architecture_propose": "architecture_propose",
    "code_scope_preview": "scope_preview",
    "code_untracked_preview": "preview_untracked",
    "code_untracked_index": "index_untracked",
    "code_index_status": "status",
    "code_search": "search",
    "code_symbol": "symbol",
    "code_symbol_search": "symbol_search",
    "code_references": "references",
    "code_graph_walk": "graph_walk",
    "code_impact": "impact",
    "code_evidence": "evidence",
    "code_review_context": "review_context",
}
# Handlers with operation-specific transactions, admission, normalization or
# provider routing. These do not become generic getattr calls.
SERVICE = KNOWLEDGE_OPERATIONS | frozenset(
    [
        "code_repository_register",
        "retrieval_policy_compare",
        "retrieval_policy_rollback_preview",
        "retrieval_policy_rollback_apply",
        "search_capabilities",
        "freshness_policy_preview",
        "freshness_policy_apply",
        "source_policy_preview",
        "engine_settings_read",
        "engine_settings_update",
        "native_tls_inspect",
        "retrieval_diagnostics",
        "retention_preview",
        "retention_execute",
        "retention_receipt",
        "embed_current_memories",
        "ingest_turn",
        "correction_request",
        "correction_batch",
        "capture_consent_inspect",
        "capture_consent_set",
        "capture_consent_history",
        "candidate_approve",
        "candidate_review_preview",
        "candidate_review_approve",
        "candidate_duplicate_dismiss",
        "forget",
        "temporal_normalize",
        "search_page",
        "trace_status",
        "search_hybrid",
        "candidate_propose_batch",
        "session_export",
        "session_export_select",
        "session_signature_verify",
        "session_import",
        "session_import_preview",
        "evaluate",
        "backup",
        "restore",
        "integrity_check",
        "credential_create",
        "credential_rotate",
        "credential_revoke",
        "credential_list",
        "relay_status",
        "health",
        "localize_conflict",
        "code_change_analysis",
        "code_freshness",
        "code_refresh",
        "code_task_context",
        "code_project_overview",
        "code_incoming_calls",
        "code_outgoing_dependencies",
        "code_repository_unregister",
        "brain_map",
        "memory_representations",
        "session_open",
    ]
)
STORE = frozenset(
    [
        "bsc_sequence_recall",
        "bsc_association_recall",
        "bsc_rebuild",
        "bsc_put_association",
        "bsc_query_association",
        "bsc_put_sequence",
        "bsc_query_sequence",
        "bsc_invalidate_projection",
        "bsc_rebuild_projections",
        "bsc_purge_expired",
        "bsc_recover_projections",
        "lifecycle_summary",
        "conflict_explain",
        "maintenance_report",
        "candidate_enqueue",
        "candidate_list",
        "candidate_inspect",
        "candidate_reject",
        "candidate_retry",
        "candidate_worker_run",
        "audit_list",
        "search",
        "remember",
        "update_preference",
        "preference_observe",
        "preference_list",
        "preference_promote",
        "preference_activate",
        "preference_inspect",
        "preference_expire",
        "session_put",
        "session_list",
        "session_get",
        "session_pin",
        "session_unpin",
        "session_delete",
        "session_clear",
        "session_close",
        "session_expire",
        "session_promote",
        "working_memory_add",
        "working_memory_get",
        "working_memory_clear",
        "correction_history",
        "inspect",
        "correct",
        "document",
        "doc_sync",
        "entity_facts",
        "entity_identity_preview",
        "entity_identity_link",
        "entity_identity_revoke",
        "decide",
        "outcome_feedback",
        "fact_trust",
        "rehearse",
        "belief_audit",
        "plant_canary",
        "canary_alerts",
        "canaries",
        "episode",
        "episodes",
        "list_facts",
        "conflict_review",
        "freshness_scan",
        "provenance_inspect",
        "provenance_migrate_imports",
        "provenance_repair",
        "stale_inspect",
        "stale_revalidate",
        "stale_revalidation_events",
        "conflict_resolve",
        "filtered_audit",
        "conflict_history",
        "candidate_duplicate_groups",
        "candidate_duplicate_dismiss",
        "candidate_explain",
        "lifecycle_integrity",
        "audit_verify",
        "audit_checkpoint",
    ]
)
PRINCIPAL = frozenset(
    [
        "bsc_sequence_recall",
        "bsc_association_recall",
        "bsc_rebuild",
        "bsc_put_association",
        "bsc_query_association",
        "bsc_put_sequence",
        "bsc_query_sequence",
        "bsc_invalidate_projection",
        "bsc_rebuild_projections",
        "bsc_purge_expired",
        "bsc_recover_projections",
        "list_facts",
        "search",
        "search_hybrid",
        "entity_identity_preview",
        "entity_identity_link",
        "entity_identity_revoke",
        "inspect",
        "correct",
        "forget",
        "conflict_explain",
        "conflict_resolve",
        "provenance_inspect",
        "provenance_repair",
        "retrieval_attribution",
        "context_packet",
        "candidate_explain",
        "candidate_duplicate_groups",
        "candidate_duplicate_dismiss",
        "candidate_list",
        "candidate_worker_run",
        "conflict_history",
        "conflict_review",
        "correction_history",
        "stale_revalidation_events",
        "freshness_scan",
        "lifecycle_integrity",
        "code_link_memory",
        "code_index_repository",
        "code_untracked_preview",
        "code_untracked_index",
        "code_repository_unregister_preview",
        "code_revision_snapshots",
        "code_revision_compare",
        "code_architecture_preview",
        "code_architecture_propose",
        "embedding_search",
        "consolidate",
        "inspect_context",
        "forget_cleanup_process",
        "enqueue_clarification",
        "clarifications",
        "clarification_answer",
        "clarification_resolve",
        "clarification_defer",
        "clarification_reopen",
        "set_uncertainty",
        "learning_summary",
        "set_retention",
    ]
)
RESULTS = frozenset(
    [
        "prospective_list",
        "evidence_list",
        "workflow_list",
        "candidate_list",
        "audit_list",
        "code_search",
        "code_symbol",
        "code_references",
        "code_graph_walk",
        "code_impact",
        "code_evidence",
        "code_memory_links",
        "clarifications",
        "graph_walk",
        "reconsolidation_events",
        "episodes",
        "list_facts",
        "entity_facts",
        "canary_alerts",
        "canaries",
        "working_memory_get",
        "preference_list",
        "session_list",
        "session_get",
    ]
)
RETRIEVAL = frozenset({"search", "search_hybrid", "embedding_search"})
STORE_AUDIT = frozenset(KNOWLEDGE_ATOMIC_WRITES) | frozenset(
    [
        "code_repository_register",
        "freshness_policy_apply",
        "retrieval_policy_rollback_apply",
        "engine_settings_update",
        "candidate_approve",
        "candidate_review_preview",
        "candidate_review_approve",
        "candidate_duplicate_dismiss",
        "ingest_turn",
        "forget",
        "retention_execute",
        "capture_consent_set",
        "correction_request",
        "correction_batch",
        "retrieval_diagnostics",
    ]
)
ATOMIC_AUDIT = frozenset(
    [
        "bsc_rebuild",
        "bsc_put_association",
        "bsc_query_association",
        "bsc_put_sequence",
        "bsc_query_sequence",
        "bsc_invalidate_projection",
        "bsc_rebuild_projections",
        "bsc_purge_expired",
        "bsc_recover_projections",
        "remember",
        "correct",
        "prospective_add",
        "prospective_update",
        "evidence_append",
        "attribution_feedback",
        "usefulness_feedback",
        "workflow_create",
        "session_open",
        "candidate_enqueue",
        "candidate_reject",
        "candidate_retry",
        "embed_current_memories",
        "provenance_repair",
        "provenance_migrate_imports",
        "rehearse",
        "outcome_feedback",
        "stale_revalidate",
        "conflict_resolve",
        "code_repository_unregister",
        "code_architecture_propose",
        "entity_identity_link",
        "entity_identity_revoke",
    ]
)
OBSERVED_AUDIT = frozenset(KNOWLEDGE_CONNECTOR_WRITES) | frozenset(
    [
        "health",
        "relay_status",
        "integrity_check",
        "session_import",
        "credential_create",
        "credential_rotate",
        "credential_revoke",
        "candidate_worker_run",
        "candidate_propose_batch",
        "backup",
        "restore",
        "update_preference",
        "preference_observe",
        "preference_promote",
        "preference_activate",
        "preference_expire",
        "session_put",
        "session_pin",
        "session_unpin",
        "session_delete",
        "session_clear",
        "session_close",
        "session_expire",
        "session_promote",
        "working_memory_add",
        "working_memory_clear",
        "doc_sync",
        "decide",
        "plant_canary",
        "episode",
        "consolidate",
        "set_uncertainty",
        "reconsolidate",
        "enqueue_clarification",
        "merge_agents",
        "set_retention",
        "purge_expired",
        "clarification_answer",
        "clarification_resolve",
        "clarification_defer",
        "clarification_reopen",
        "learning_feedback",
        "code_refresh",
        "code_untracked_index",
        "code_link_memory",
        "code_index_repository",
        "retrieval_attribution",
        "context_packet",
        "forget_cleanup_process",
    ]
)
ERROR_NONE = frozenset(
    [
        "source_policy_preview",
        "code_repository_register",
        "retrieval_policy_compare",
        "search_capabilities",
        "freshness_policy_preview",
        "freshness_policy_apply",
        "retrieval_policy_rollback_preview",
        "retrieval_policy_rollback_apply",
        "engine_settings_read",
        "engine_settings_update",
        "native_tls_inspect",
        "memory_representations",
        "audit_list",
        "audit_verify",
        "audit_checkpoint",
        "lifecycle_integrity",
        "correction_request",
        "correction_batch",
        "session_import_preview",
        "session_export_select",
        "session_signature_verify",
        "code_scope_preview",
        "code_untracked_preview",
        "code_repository_unregister_preview",
    ]
)
REDACT_AUDIT = frozenset(
    [
        "ingest_turn",
        "candidate_propose_batch",
        "session_import",
        "candidate_review_approve",
    ]
)


def bind_execution(registry):
    """Return independent frozen Operation records with reviewed execution data."""
    names = set(registry)
    if names != STORE | SERVICE | IMPROVEMENTS | RESEARCH | set(CODE):
        raise ValueError("operation lacks reviewed routing ownership")
    groups = [
        STORE,
        IMPROVEMENTS,
        RESEARCH,
        set(CODE),
        SERVICE,
        PRINCIPAL,
        RESULTS,
        RETRIEVAL,
        STORE_AUDIT,
        ATOMIC_AUDIT,
        OBSERVED_AUDIT,
        ERROR_NONE,
        REDACT_AUDIT,
    ]
    if any(set(g) - names for g in groups):
        raise ValueError("execution policy references unknown operation")
    if (
        STORE_AUDIT & ATOMIC_AUDIT
        or STORE_AUDIT & OBSERVED_AUDIT
        or ATOMIC_AUDIT & OBSERVED_AUDIT
    ):
        raise ValueError("ambiguous audit owner")
    if any(
        registry[n].mutating and n not in STORE_AUDIT | ATOMIC_AUDIT | OBSERVED_AUDIT
        for n in names
    ):
        raise ValueError("mutation lacks explicit audit ownership")
    result = {}
    for name, spec in registry.items():
        owner = (
            "service"
            if name in SERVICE
            else "improvements"
            if name in IMPROVEMENTS
            else "research"
            if name in RESEARCH
            else "code_index"
            if name in CODE
            else "store"
        )
        audit = (
            "store"
            if name in STORE_AUDIT
            else "service_atomic"
            if name in ATOMIC_AUDIT
            else "service_observed"
            if name in OBSERVED_AUDIT
            else "none"
        )
        result[name] = replace(
            spec,
            owner=owner,
            handler=CODE.get(name, name),
            principal_arg="principal" if name in PRINCIPAL else None,
            result_key="retrieval"
            if name in RETRIEVAL
            else "results"
            if name in RESULTS
            else None,
            audit_owner=audit,
            error_audit="diagnostic"
            if name == "retrieval_diagnostics"
            else "none"
            if name in ERROR_NONE
            else "service",
            redact_audit=name in REDACT_AUDIT,
        )
    return result
