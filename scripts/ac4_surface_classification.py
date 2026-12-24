#!/usr/bin/env python3
"""Classify every public-only MCP registration for PR7 AC4.

The backend parity inventory compares registered tool *names* and schemas.  A
name difference is not a capability gap: several authority tools are registered
without the public ``memory_`` prefix, and several public operations are
implemented by a different authority contract.  This script traces each
public-only registration to its canonical operation, its dispatch owner and
handler, the handler's defining module, and the authority surface that covers
the same canonical operation.  The result is a checked contract, not a parity
claim.

Run ``--check`` to fail when the checked contract is stale.
"""
from __future__ import annotations

import argparse
import inspect
import json
import re
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONTRACT = ROOT / "contracts" / "ac4_surface_classification.json"
SCHEMA_VERSION = 1
_TABLE = re.compile(r"(?:FROM|INTO|UPDATE|JOIN)\s+([a-z_][a-z0-9_]*)", re.I)
_IGNORED_TABLES = {"none", "set", "the", "palimpsest"}

# The authority application registers these only when the corresponding
# factory option is supplied.  Each entry names the option and the source
# branch that registers the tool, so the classification cannot silently drop a
# conditional surface.
AUTHORITY_CONDITIONAL = {
    "document": (
        "memory_documents",
        "adapters/opensearch_authority_mcp.py:memory_document",
        "Hermes MEMORY.md/USER.md reads require the memory_documents runtime",
    ),
    "doc_sync": (
        "memory_documents",
        "adapters/opensearch_authority_mcp.py:memory_doc_sync",
        "Hermes document CAS sync requires the memory_documents runtime",
    ),
}

# Public operations whose user intent is served by an authority operation with
# a deliberately different contract.  None of these fall back to SQLite: an
# unsupported call raises, and the authority contract is bounded and named.
AUTHORITY_SUBSTITUTES = {
    "search": (
        "memory_search_hybrid",
        "palimpsest/domains/opensearch/authority.py:search",
        "Authority recall is fused lexical+vector current/temporal search; there is no separate lexical-only mode",
    ),
    "search_page": (
        "memory_search_hybrid_page",
        "adapters/opensearch_authority_mcp.py:memory_search_hybrid_page",
        "Authority continuation paging is opt-in (paging_enabled) and returns prefetch_applied",
    ),
    "retrieval_attribution": (
        "memory_retrieve_with_attribution",
        "adapters/opensearch_authority_mcp.py:memory_retrieve_with_attribution",
        "Authority retrieval and scoped attribution receipt issuance are one confirmed write",
    ),
    "ingest_turn": (
        "candidate_capture",
        "adapters/opensearch_candidate_mcp.py:candidate_capture",
        "Authority capture admits an explicit turn_id plus extracted facts; it does not persist SQLite source_turns",
    ),
    "candidate_enqueue": (
        "candidate_capture",
        "adapters/opensearch_candidate_mcp.py:candidate_capture",
        "Authority candidates are admitted from a captured turn, not from arbitrary content enqueue",
    ),
}

# Public-only operations that manage state outside the authoritative memory
# document and have no OpenSearch service implementing that state.  This is an
# explicit, evidence-backed non-goal list: each subsystem names the handler
# module and the SQLite schema it owns.
NON_GOALS = {
    "code_index": {
        "tools": (
            "code_architecture_preview", "code_architecture_propose",
            "code_change_analysis", "code_evidence", "code_freshness",
            "code_graph_walk", "code_impact", "code_incoming_calls",
            "code_index_repository", "code_index_status", "code_link_memory",
            "code_memory_links", "code_outgoing_dependencies",
            "code_project_overview", "code_references", "code_refresh",
            "code_repository_unregister", "code_repository_unregister_preview",
            "code_review_context", "code_revision_compare",
            "code_revision_snapshots", "code_scope_preview", "code_search",
            "code_symbol", "code_symbol_search", "code_task_context",
            "code_untracked_index", "code_untracked_preview",
        ),
        "subsystem": "code index (SQLite code_* tables)",
        "reason": (
            "Handler is CodingTools/CodeIndex over the local code_* schema; no "
            "OpenSearch authority service owns repositories, symbols or edges."
        ),
    },
    "research": {
        "tools": (
            "clarification_answer", "clarification_defer", "clarification_reopen",
            "clarification_resolve", "clarifications", "consolidate",
            "embedding_search", "forget_cleanup_process", "graph_walk",
            "inspect_context", "learning_feedback", "learning_summary",
            "reconsolidate", "reconsolidation_events", "redact",
            "set_uncertainty", "enqueue_clarification",
        ),
        "subsystem": "research layer (SQLite clarifications/episodes/learning tables)",
        "reason": (
            "ResearchLayer owns local clarification, consolidation, learning and "
            "reconsolidation tables; the authority bounded core has no such service."
        ),
    },
    "improvements": {
        "tools": (
            "context_packet", "intent_route", "prospective_add",
            "prospective_list", "usefulness_feedback",
        ),
        "subsystem": "improvements layer (SQLite prospective/learning tables)",
        "reason": (
            "MemoryImprovements owns local prospective memory, intent routing and "
            "usefulness/learning ledgers; no authority operation selects it."
        ),
    },
    "sessions": {
        "tools": (
            "session_clear", "session_close", "session_delete", "session_expire",
            "session_export", "session_export_select", "session_get",
            "session_import", "session_import_preview", "session_list",
            "session_open", "session_pin", "session_promote", "session_put",
            "session_signature_verify", "session_unpin",
        ),
        "subsystem": "local session state (SQLite sessions/session_pins)",
        "reason": (
            "Session handlers read and write the local sessions and session_pins "
            "tables; the authority document store has no session subsystem."
        ),
    },
    "working_memory": {
        "tools": (
            "working_memory_add", "working_memory_clear", "working_memory_get",
        ),
        "subsystem": "local working memory (SQLite working_memory)",
        "reason": (
            "Working-memory handlers use the SQLite working_memory table and are "
            "not part of the authoritative record document."
        ),
    },
    "preferences": {
        "tools": (
            "preference_activate", "preference_expire", "preference_inspect",
            "preference_list", "preference_observe", "preference_promote",
            "update_preference",
        ),
        "subsystem": "local preference lifecycle (SQLite preference tables)",
        "reason": (
            "Preference handlers mutate the SQLite preference lifecycle; the "
            "authority contract has no preference activation/expiry operation."
        ),
    },
    "lifecycle": {
        "tools": (
            "belief_audit", "decide", "entity_facts", "entity_identity_link",
            "entity_identity_preview", "entity_identity_revoke", "episode",
            "episodes", "filtered_audit", "freshness_scan",
            "lifecycle_integrity", "lifecycle_summary", "maintenance_report",
            "outcome_feedback", "provenance_inspect", "provenance_repair",
            "rehearse", "stale_inspect", "stale_revalidate",
            "stale_revalidation_events",
        ),
        "subsystem": "SQLite memory lifecycle (trust/rehearsal/staleness/entities)",
        "reason": (
            "These handlers own SQLite lifecycle, trust, rehearsal, staleness, "
            "entity-identity and filtered-audit tables. The documented authority "
            "bounded core excludes them; none is silently served by OpenSearch."
        ),
    },
    "bsc_projection_maintenance": {
        "tools": (
            "bsc_invalidate_projection", "bsc_purge_expired", "bsc_rebuild",
            "bsc_rebuild_projections", "bsc_recover_projections",
        ),
        "subsystem": "SQLite BSC projection bookkeeping (bsc_projections)",
        "reason": (
            "These operations update the SQLite bsc_projections status/idempotency "
            "ledger. Authority BSC materializes typed OpenSearch documents from "
            "the current revision; it has no status column to invalidate/recover."
        ),
    },
    "candidate_review_workflow": {
        "tools": (
            "candidate_duplicate_groups", "candidate_explain",
            "candidate_propose_batch", "candidate_retry",
            "candidate_review_approve", "candidate_review_preview",
        ),
        "subsystem": "SQLite candidate review workflow (semantic_candidates/source_turns)",
        "reason": (
            "Batch proposal, duplicate grouping, explanation, retry and reviewer "
            "approval are SQLite review-workflow operations; the authority "
            "candidate service exposes capture/inspect/list/approve/reject/recover."
        ),
    },
    "source_connectors": {
        "tools": (
            "source_graph", "source_inspect", "source_list",
            "source_memory_list", "source_memory_propose", "source_policy_apply",
            "source_policy_preview", "source_refresh_history", "source_search",
            "source_upload_preview",
        ),
        "subsystem": "SQLite source connectors (knowledge_sources/source_* tables)",
        "reason": (
            "KnowledgeBoundary owns source registration, ACLs, Git refresh and "
            "upload previews. The authority exposes only operator-managed document "
            "reads/sync status via document_runtime, not general connectors."
        ),
    },
    "local_service": {
        "tools": (
            "brain_map", "correction_batch", "correction_request", "embed_current_memories",
            "engine_settings_read", "engine_settings_update", "knowledge_status",
            "localize_conflict", "memory_representations", "native_tls_inspect",
            "search_capabilities", "temporal_normalize", "trace_status",
            "retrieval_diagnostics",
        ),
        "subsystem": "local Service/admin features",
        "reason": (
            "The handler selects local process state, SQLite lifecycle, "
            "admin settings, tracing or pure computation. The authority surface "
            "exposes no equivalent operation and does not fall back to SQLite."
        ),
    },
}
NON_GOAL_BY_TOOL = {
    tool: (name, group) for name, group in NON_GOALS.items() for tool in group["tools"]
}

# Public-only canonical operations that must be resolved by a dispatch branch
# rather than an attribute named after the registry handler.
SPECIAL_HANDLERS = {
    "candidate_propose_batch": ("palimpsest.domains.review.candidate_capture", "propose_candidates"),
    "code_change_analysis": ("palimpsest.domains.repositories.coding", "CodingTools.change_analysis"),
    "code_freshness": ("palimpsest.domains.repositories.coding", "CodingTools.freshness"),
    "code_refresh": ("palimpsest.domains.repositories.coding", "CodingTools.refresh"),
    "code_incoming_calls": ("palimpsest.domains.repositories.coding", "CodingTools.incoming_calls"),
    "code_outgoing_dependencies": ("palimpsest.domains.repositories.coding", "CodingTools.outgoing_dependencies"),
    "code_project_overview": ("palimpsest.domains.repositories.project_overview", "project_overview"),
    "code_repository_unregister": ("palimpsest.domains.repositories.code_index", "CodeIndex.unregister_repository"),
    "code_task_context": ("palimpsest.domains.repositories.coding", "CodingTools.task_context"),
    "correction_batch": ("palimpsest.domains.lifecycle.explicit_corrections", "batch_request"),
    "embed_current_memories": ("palimpsest.domains.knowledge.research", "ResearchLayer.embed_current_memories"),
    "engine_settings_read": ("palimpsest.domains.operations.admin_settings", "EngineSettings.read"),
    "engine_settings_update": ("palimpsest.domains.operations.admin_settings", "EngineSettings.update"),
    "localize_conflict": ("palimpsest.domains.retrieval.originals", "localize_conflict"),
    "memory_representations": ("palimpsest.domains.bsc.atlas_representations", "memory_representations"),
    "native_tls_inspect": ("palimpsest.native_tls_inspection", "inspect_configured_native_tls"),
    "search_capabilities": ("palimpsest.domains.retrieval.search_capabilities", "capabilities"),
    "search_page": ("palimpsest.domains.retrieval.search_pagination", "search_page"),
    "session_export": ("palimpsest.domains.knowledge.session_handoff", "session_export"),
    "session_export_select": ("palimpsest.domains.knowledge.session_export_selection", "export_selected"),
    "session_import": ("palimpsest.domains.knowledge.session_handoff", "session_import"),
    "session_import_preview": ("palimpsest.domains.knowledge.session_handoff", "session_import_preview"),
    "session_signature_verify": ("palimpsest.domains.knowledge.handoff_signatures", "verify"),
    "source_policy_apply": ("palimpsest.domains.knowledge.knowledge_service", "KnowledgeBoundary._source_policy_apply"),
    "source_policy_preview": ("palimpsest.domains.knowledge.knowledge_service", "KnowledgeBoundary.dispatch"),
    "source_upload_preview": ("palimpsest.domains.knowledge.knowledge_service", "KnowledgeBoundary.dispatch"),
    "temporal_normalize": ("palimpsest.domains.retrieval.temporal", "normalize"),
    "trace_status": ("palimpsest.domains.operations.service", "Service._dispatch"),
    "brain_map": ("palimpsest.domains.cognition.brain_map", "brain_map"),
}
COMPOUND_NON_GOALS = {"compound:memory_canary_status": "lifecycle"}


def _relative(path: str | None) -> str | None:
    if not path:
        return None
    try:
        return str(Path(path).resolve().relative_to(ROOT))
    except ValueError:
        return path


def _line_of(obj) -> int | None:
    try:
        return inspect.getsourcelines(obj)[1]
    except (OSError, TypeError):
        return None


def _resolve_attr(module_name: str, dotted: str):
    import importlib

    module = importlib.import_module(module_name)
    target = module
    for part in dotted.split("."):
        target = getattr(target, part)
    return target


def _handler_source(obj) -> tuple[str | None, int | None, list[str]]:
    try:
        source = textwrap.dedent(inspect.getsource(obj))
        tables = sorted({
            table.lower() for table in _TABLE.findall(source)
            if table.lower() not in _IGNORED_TABLES
        })
        return _relative(inspect.getsourcefile(obj)), _line_of(obj), tables
    except (OSError, TypeError):
        return None, None, []


def _handler_trace(canonical: str, spec):
    """Return the exact handler object and its defining module for one operation."""
    from palimpsest.code_index import CodeIndex
    from palimpsest.coding import CodingTools
    from palimpsest.improvements import MemoryImprovements
    from palimpsest.research import ResearchLayer
    from palimpsest.service import Service
    from palimpsest.store import Store

    owners = {
        "code_index": CodeIndex,
        "research": ResearchLayer,
        "improvements": MemoryImprovements,
    }
    candidates = []
    if spec.owner == "service":
        candidates = [Service, Store, CodingTools]
    elif spec.owner == "store":
        candidates = [Store]
    elif spec.owner in owners:
        candidates = [owners[spec.owner]]
    for cls in candidates:
        handler = getattr(cls, spec.handler, None)
        if handler is not None:
            module, line, tables = _handler_source(handler)
            return {
                "handler": f"{cls.__name__}.{spec.handler}",
                "handler_module": module,
                "handler_line": line,
                "tables": tables,
            }
    special = SPECIAL_HANDLERS.get(canonical)
    if special is not None:
        module_name, dotted = special
        target = _resolve_attr(module_name, dotted)
        module, line, tables = _handler_source(target)
        return {
            "handler": f"{module_name}.{dotted}",
            "handler_module": module,
            "handler_line": line,
            "tables": tables,
        }
    # KnowledgeBoundary ops dispatch through a versioned operation method.
    from contracts.knowledge import ALL as KNOWLEDGE_OPERATIONS

    if canonical in KNOWLEDGE_OPERATIONS:
        from palimpsest.knowledge_sources import KnowledgeSources

        method = getattr(KnowledgeSources, f"_op_{canonical}", None)
        if method is not None:
            module, line, tables = _handler_source(method)
            return {
                "handler": f"KnowledgeSources._op_{canonical}",
                "handler_module": module,
                "handler_line": line,
                "tables": tables,
            }
    return {"handler": None, "handler_module": None, "handler_line": None, "tables": []}


def _canonical_surface() -> dict:
    from adapters.contract_parity import resolve_mcp_to_canon
    from contracts.operations import REGISTRY
    from scripts.backend_parity_inventory import collect_inventory

    report = collect_inventory()
    base = report["inventory"]
    enabled = report["opt_in_authority_inventory"]

    def canonical_map(names):
        result = {}
        for name in names:
            canonical, via = resolve_mcp_to_canon(name, REGISTRY)
            result.setdefault(canonical or f"compound:{name}", []).append({
                "tool": name,
                "via": via,
            })
        return result

    public_only = canonical_map(base["public_only_tools"])
    authority_default = canonical_map(base["authority_tool_names"])
    authority_enabled = canonical_map(enabled["authority_tool_names"])
    return {
        "report": report,
        "public_only": public_only,
        "authority_default": authority_default,
        "authority_enabled": authority_enabled,
    }


def _classify(canonical: str, public_rows, authority_default, authority_enabled) -> dict:
    authority_tools = sorted({
        row["tool"]
        for surface in (authority_default, authority_enabled)
        for row in surface.get(canonical, [])
    })
    authority_via = "canonical" if authority_tools else None
    if canonical in authority_default:
        authority_via = "default"
    if canonical in authority_enabled and authority_via != "default":
        authority_via = "opt_in"
    if authority_tools or canonical in authority_default or canonical in authority_enabled:
        public_names = {row["tool"] for row in public_rows}
        if authority_tools and set(authority_tools) == public_names:
            name_note = "under the same MCP name"
        elif authority_tools:
            name_note = "under the authority MCP name(s) " + ", ".join(authority_tools)
        else:
            name_note = "on the authority surface"
        return {
            "classification": "authority_equivalent",
            "authority_tools": authority_tools,
            "authority_via": authority_via,
            "subsystem": None,
            "reason": (
                f"The authority surface registers the same canonical operation {name_note}; "
                "no SQLite dispatch is selected when the authority server is used."
            ),
        }
    if canonical in AUTHORITY_CONDITIONAL:
        option, source, reason = AUTHORITY_CONDITIONAL[canonical]
        return {
            "classification": "authority_conditional",
            "authority_tools": [],
            "authority_via": option,
            "subsystem": option,
            "reason": f"{reason} ({source})",
        }
    if canonical in AUTHORITY_SUBSTITUTES:
        tool, source, reason = AUTHORITY_SUBSTITUTES[canonical]
        return {
            "classification": "authority_substitute",
            "authority_tools": [tool],
            "authority_via": "substitute",
            "subsystem": None,
            "reason": f"{reason} ({source})",
        }
    group_name = NON_GOAL_BY_TOOL.get(canonical)
    if group_name is not None:
        group_name = group_name[0]
    elif canonical in COMPOUND_NON_GOALS:
        group_name = COMPOUND_NON_GOALS[canonical]
    else:
        for row in public_rows:
            hit = NON_GOAL_BY_TOOL.get(row["tool"])
            if hit is not None:
                group_name = hit[0]
                break
    if group_name is None:
        return {
            "classification": "unclassified",
            "authority_tools": [],
            "authority_via": None,
            "subsystem": None,
            "reason": "No authority contract and no evidence-backed non-goal group.",
        }
    group = NON_GOALS[group_name]
    return {
        "classification": "local_subsystem_non_goal",
        "authority_tools": [],
        "authority_via": None,
        "subsystem": group["subsystem"],
        "reason": group["reason"],
    }


def build_classification() -> dict:
    from contracts.operations import REGISTRY

    surfaces = _canonical_surface()
    public_only = surfaces["public_only"]
    authority_default = surfaces["authority_default"]
    authority_enabled = surfaces["authority_enabled"]

    operations = []
    for canonical in sorted(public_only):
        rows = public_only[canonical]
        spec = REGISTRY.get(canonical)
        if spec is None:
            trace = {"handler": None, "handler_module": None, "handler_line": None, "tables": []}
            owner = None
            registry_handler = None
        else:
            trace = _handler_trace(canonical, spec)
            owner = spec.owner
            registry_handler = spec.handler
        verdict = _classify(canonical, rows, authority_default, authority_enabled)
        operations.append({
            "mcp_tools": sorted(row["tool"] for row in rows),
            "resolution": sorted({row["via"] for row in rows}),
            "canonical": canonical,
            "owner": owner,
            "registry_handler": registry_handler,
            **trace,
            **verdict,
        })
    counts = {}
    for row in operations:
        counts[row["classification"]] = counts.get(row["classification"], 0) + 1
    return {
        "schema_version": SCHEMA_VERSION,
        "surface": {
            "basis": "public MCP registrations absent from both default and opt-in authority registrations",
            "public_only_registrations": sum(len(row["mcp_tools"]) for row in operations),
            "canonical_operations": len(operations),
            "counts_by_classification": dict(sorted(counts.items())),
        },
        "authority_conditional_options": sorted(AUTHORITY_CONDITIONAL),
        "operations": operations,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="rewrite the checked contract")
    parser.add_argument("--check", action="store_true", help="fail when the contract is stale")
    args = parser.parse_args()
    report = build_classification()
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.write:
        CONTRACT.write_text(rendered)
        print(CONTRACT)
        return 0
    if args.check:
        if not CONTRACT.exists():
            parser.error("classification contract is missing; run --write")
        if CONTRACT.read_text() != rendered:
            parser.error("classification contract is stale; rerun --write and review the diff")
        return 0
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
