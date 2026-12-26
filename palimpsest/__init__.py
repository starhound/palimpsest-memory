"""Palimpsest public package and domain-module compatibility imports."""
from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys

# Canonical domain modules live below ``domains``. Historic flat import
# spellings resolve to those same module objects; no compatibility stubs exist.
_DOMAIN_MODULES = {
    "opensearch_aggregate": "domains.opensearch.aggregate",
    "opensearch_attribution": "domains.opensearch.attribution",
    "opensearch_attribution_recovery": "domains.opensearch.attribution_recovery",
    "opensearch_audit": "domains.opensearch.audit",
    "opensearch_authority": "domains.opensearch.authority",
    "opensearch_candidates": "domains.opensearch.candidates",
    "opensearch_conflict_resolution": "domains.opensearch.conflict_resolution",
    "opensearch_credentials": "domains.opensearch.credentials",
    "opensearch_document_read": "domains.opensearch.document_read",
    "opensearch_document_sync": "domains.opensearch.document_sync",
    "opensearch_drift": "domains.opensearch.drift",
    "opensearch_hms": "domains.opensearch.hms",
    "opensearch_literal_bsc": "domains.opensearch.literal_bsc",
    "opensearch_memory_documents": "domains.opensearch.memory_documents",
    "opensearch_proposal_review": "domains.opensearch.proposal_review",
    "opensearch_protected_review": "domains.opensearch.protected_review",
    "opensearch_provenance": "domains.opensearch.provenance",
    "opensearch_relationship": "domains.opensearch.relationship",
    "opensearch_retention_receipt": "domains.opensearch.retention_receipt",
    "opensearch_retrieval_controls": "domains.opensearch.retrieval_controls",
    "opensearch_revision": "domains.opensearch.revision",
    "opensearch_search_envelope": "domains.opensearch.search_envelope",
    "opensearch_service": "domains.opensearch.service",
    "opensearch_sidecar_inventory": "domains.opensearch.sidecar_inventory",
    "opensearch_sidecar_recovery": "domains.opensearch.sidecar_recovery",
    "atlas_representations": "domains.bsc.atlas_representations",
    "bsc_association": "domains.bsc.bsc_association",
    "bsc_association_projection": "domains.bsc.bsc_association_projection",
    "bsc_binding_inspection": "domains.bsc.bsc_binding_inspection",
    "bsc_binding_reconciliation": "domains.bsc.bsc_binding_reconciliation",
    "bsc_projection": "domains.bsc.bsc_projection",
    "bsc_role_binding_fixture": "domains.bsc.bsc_role_binding_fixture",
    "bsc_sequence": "domains.bsc.bsc_sequence",
    "bsc_sequence_projection": "domains.bsc.bsc_sequence_projection",
    "bsc_source_binding": "domains.bsc.bsc_source_binding",
    "holographic": "domains.bsc.holographic",
    "native_hms": "domains.bsc.native_hms",
    "brain_map": "domains.cognition.brain_map",
    "brain_overview": "domains.cognition.brain_overview",
    "cog_episodes": "domains.cognition.cog_episodes",
    "cog_practice": "domains.cognition.cog_practice",
    "cog_router": "domains.cognition.cog_router",
    "cog_timeline": "domains.cognition.cog_timeline",
    "cog_token": "domains.cognition.cog_token",
    "cognition_bridge": "domains.cognition.cognition_bridge",
    "cognition_lifecycle": "domains.cognition.engine_lifecycle",
    "cognition_remote_maintenance": "domains.cognition.remote_maintenance",
    "cognition_maintenance_operator": "domains.cognition.maintenance_operator",
    "cognition_materialization": "domains.cognition.materialization",
    "cognition_output": "domains.cognition.cognition_output",
    "graph_activity": "domains.cognition.graph_activity",
    "collection_stream": "domains.knowledge.collection_stream",
    "document_entries": "domains.knowledge.document_entries",
    "google_source_oauth": "domains.knowledge.google_source_oauth",
    "handoff_signatures": "domains.knowledge.handoff_signatures",
    "ingestion": "domains.knowledge.ingestion",
    "knowledge_accounts": "domains.knowledge.knowledge_accounts",
    "knowledge_connectors": "domains.knowledge.knowledge_connectors",
    "knowledge_git": "domains.knowledge.knowledge_git",
    "knowledge_service": "domains.knowledge.knowledge_service",
    "knowledge_sources": "domains.knowledge.knowledge_sources",
    "microsoft_source_oauth": "domains.knowledge.microsoft_source_oauth",
    "source_policy": "domains.knowledge.source_policy",
    "source_refresh": "domains.knowledge.source_refresh",
    "source_turns": "domains.knowledge.source_turns",
    "session_export_selection": "domains.knowledge.session_export_selection",
    "session_handoff": "domains.knowledge.session_handoff",
    "improvements": "domains.knowledge.improvements",
    "research": "domains.knowledge.research",
    "embedding_provider": "domains.vectors.embedding_provider",
    "mongo_vector_backend": "domains.vectors.mongo_vector_backend",
    "native_search_backends": "domains.vectors.native_search_backends",
    "vector_adapters": "domains.vectors.vector_adapters",
    "vector_identity": "domains.vectors.vector_identity",
    "vector_invalidation": "domains.vectors.vector_invalidation",
    "vector_lifecycle": "domains.vectors.vector_lifecycle",
    "vector_store": "domains.vectors.vector_store",
    "weaviate_vector_backend": "domains.vectors.weaviate_vector_backend",
    "filter_diagnostics": "domains.retrieval.filter_diagnostics",
    "freshness": "domains.retrieval.freshness",
    "freshness_impact": "domains.retrieval.freshness_impact",
    "lexical_alias_packs": "domains.retrieval.lexical_alias_packs",
    "multilingual_normalization": "domains.retrieval.multilingual_normalization",
    "originals": "domains.retrieval.originals",
    "query_expansion": "domains.retrieval.query_expansion",
    "read_overload": "domains.retrieval.read_overload",
    "result_diversity": "domains.retrieval.result_diversity",
    "retrieval_comparison": "domains.retrieval.retrieval_comparison",
    "retrieval_policy_rollback": "domains.retrieval.retrieval_policy_rollback",
    "retrieval_reason_trace": "domains.retrieval.retrieval_reason_trace",
    "search_capabilities": "domains.retrieval.search_capabilities",
    "search_pagination": "domains.retrieval.search_pagination",
    "temporal": "domains.retrieval.temporal",
    "typo_fallback": "domains.retrieval.typo_fallback",
    "coding_evaluation": "domains.evaluation.coding_evaluation",
    "contract_benchmark": "domains.evaluation.contract_benchmark",
    "embedding_experiment": "domains.evaluation.embedding_experiment",
    "evaluation": "domains.evaluation.evaluation",
    "repository_evaluation": "domains.evaluation.repository_evaluation",
    "seere_eval_v2": "domains.evaluation.seere_eval_v2",
    "usefulness_evaluation": "domains.evaluation.usefulness_evaluation",
    "value_benchmark": "domains.evaluation.value_benchmark",
    "correction_diff": "domains.lifecycle.correction_diff",
    "explicit_corrections": "domains.lifecycle.explicit_corrections",
    "lifecycle_activity": "domains.lifecycle.lifecycle_activity",
    "recovery": "domains.lifecycle.recovery",
    "recovery_current_state": "domains.lifecycle.recovery_current_state",
    "recovery_migration": "domains.lifecycle.recovery_migration",
    "retention": "domains.lifecycle.retention",
    "retired": "domains.lifecycle.retired",
    "revision_retention_migration": "domains.lifecycle.revision_retention_migration",
    "attribution_key": "domains.review.attribution_key",
    "candidate_capture": "domains.review.candidate_capture",
    "candidate_duplicate_schema": "domains.review.candidate_duplicate_schema",
    "candidate_adjudication": "domains.review.candidate_adjudication",
    "candidate_duplicates": "domains.review.candidate_duplicates",
    "candidate_explanations": "domains.review.candidate_explanations",
    "candidate_review": "domains.review.candidate_review",
    "capture_commitment": "domains.review.capture_commitment",
    "capture_consent": "domains.review.capture_consent",
    "code_index": "domains.repositories.code_index",
    "coding": "domains.repositories.coding",
    "coding_search": "domains.repositories.coding_search",
    "git_inventory": "domains.repositories.git_inventory",
    "module_cycles": "domains.repositories.module_cycles",
    "project_overview": "domains.repositories.project_overview",
    "repository_architecture": "domains.repositories.repository_architecture",
    "repository_history": "domains.repositories.repository_history",
    "repository_history_migration": "domains.repositories.repository_history_migration",
    "repository_observation": "domains.repositories.repository_observation",
    "repository_registration": "domains.repositories.repository_registration",
    "repository_registration_migration": "domains.repositories.repository_registration_migration",
    "entity_identity": "domains.storage.entity_identity",
    "identity": "domains.storage.identity",
    "reverse_import": "domains.storage.reverse_import",
    "schema": "domains.storage.schema",
    "security": "domains.storage.security",
    "sqlite_authority_import": "domains.storage.sqlite_authority_import",
    "sqlite_authority_source": "domains.storage.sqlite_authority_source",
    "sqlite_opensearch_migration": "domains.storage.sqlite_opensearch_migration",
    "admin_settings": "domains.operations.admin_settings",
    "audit": "domains.operations.audit",
    "authority_usage": "domains.operations.authority_usage",
    "client": "domains.operations.client",
    "client_setup": "domains.operations.client_setup",
    "client_setup_common": "domains.operations.client_setup_common",
    # These canonical compatibility modules delegate to the unchanged host
    # integration implementations, preserving plugin entry-point identity.
    "hermes_patch": "domains.operations.hermes_patch",
    "hermes_setup": "domains.operations.hermes_setup",
    "openclaw_setup": "domains.operations.openclaw_setup",
    "install_profile": "domains.operations.install_profile",
    "launcher": "domains.operations.launcher",
    "merge": "domains.operations.merge",
    "migrate_cli": "domains.operations.migrate_cli",
    "observability": "domains.operations.observability",
    "operator_diagnostics": "domains.operations.operator_diagnostics",
    "operator_mode": "domains.operations.operator_mode",
    "owned_process": "domains.operations.owned_process",
    "parsers": "domains.operations.parsers",
    "sensitive_paths": "domains.operations.sensitive_paths",
    "storage": "domains.operations.storage",
    "tracing": "domains.operations.tracing",
    "typescript_path_aliases": "domains.operations.typescript_path_aliases",
    "unresolved_syntax": "domains.operations.unresolved_syntax",
    "service": "domains.operations.service",
}
_LEGACY_BY_CANONICAL = {f"palimpsest.{v}": f"palimpsest.{k}" for k, v in _DOMAIN_MODULES.items()}
_CANONICAL_BY_LEGACY = {legacy: canonical for canonical, legacy in _LEGACY_BY_CANONICAL.items()}


class _DomainAliasLoader(importlib.abc.Loader):
    def __init__(self, fullname: str, canonical: str):
        self.fullname = fullname
        self.canonical = canonical

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        loaded = importlib.import_module(self.canonical)
        sys.modules[self.fullname] = loaded
        parent, _, child = self.fullname.rpartition(".")
        setattr(sys.modules[parent], child, loaded)


class _DomainAliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        canonical = _CANONICAL_BY_LEGACY.get(fullname)
        if canonical is not None:
            return importlib.util.spec_from_loader(fullname, _DomainAliasLoader(fullname, canonical))

        return None


if not any(type(finder) is _DomainAliasFinder for finder in sys.meta_path):
    sys.meta_path.insert(0, _DomainAliasFinder())


def __getattr__(name: str):
    canonical = _DOMAIN_MODULES.get(name)
    if canonical is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(f"{__name__}.{canonical}")
    sys.modules[f"{__name__}.{name}"] = module
    globals()[name] = module
    return module


__all__ = tuple(_DOMAIN_MODULES)