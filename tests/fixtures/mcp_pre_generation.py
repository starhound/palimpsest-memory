"""Frozen pre-generation MCP signatures from26cbd86; no engine execution.
Same installed SDK generates both schemas, so dependency-version changes are
not mistaken for source-contract drift. Never regenerate from current tools.
"""
from typing import Annotated, Literal
from pydantic import Field
from mcp.types import ToolAnnotations
from adapters.palimpsest_mcp import StrictFastMCP
mcp = StrictFastMCP("palimpsest")
_RO = ToolAnnotations(readOnlyHint=True)
_RW = ToolAnnotations(readOnlyHint=False)

@mcp.tool(annotations=_RO)
def memory_audit_verify(checkpoint: dict | None=None, public_key: str | None=None) -> dict:
    """Verify the scoped audit chain and optionally an independently trusted checkpoint."""
    pass

@mcp.tool(annotations=_RO)
def memory_capture_consent_inspect() -> dict:
    """Inspect current actor-scoped capture controls, including the legacy default."""
    pass

@mcp.tool(annotations=_RO)
def memory_capture_consent_history(limit: Annotated[int, Field(ge=1, le=500)]=50) -> dict:
    """Read immutable capture policy versions, newest first."""
    pass

@mcp.tool(annotations=_RW)
def memory_capture_consent_set(state: Literal['active', 'paused', 'revoked'], denied_categories: list[str], retention: Literal['durable', 'no_capture'], existing_history: Literal['retain', 'separate_erasure'], source: str, expected_version: Annotated[int, Field(ge=0)]) -> dict:
    """Explicit full policy replacement with optimistic version check. No history is erased.

    state: active/paused/revoked. retention: durable/no_capture.
    existing_history: retain/separate_erasure (requires a separate authorized operation).
    Inspect first; categories are coarse labels, not a semantic sensitive-data classifier.
    """
    pass

@mcp.tool(annotations=_RO)
def memory_audit_checkpoint() -> dict:
    """Sign a scoped checkpoint with the operator-configured Ed25519 key."""
    pass

@mcp.tool(annotations=_RO)
def memory_search_page(query: str, limit: Annotated[int, Field(ge=1, le=100)]=20, cursor: str | None=None, as_of: str | None=None, prefetch: bool=False, resolve: bool=True, overlap_start: str | None=None, overlap_end: str | None=None, relationship_policy: dict | None=None, typo_policy: dict | None=None, expansion_policy: dict | None=None) -> dict:
    """Bounded lexical snapshot pages. Repeat identical arguments with next_cursor.
    Mutations, revocation or expiry may refuse the cursor; restart explicitly.
    This is not exhaustive hybrid/vector pagination. Interval filters are
    explicitly rejected; use memory_search or memory_search_hybrid instead."""
    pass

@mcp.tool(annotations=_RO)
def memory_search(query: str, limit: Annotated[int, Field(ge=1, le=1000)]=5, as_of: str | None=None, overlap_start: str | None=None, overlap_end: str | None=None, relationship_policy: dict | None=None, typo_policy: dict | None=None, normalization_policy: dict | None=None, diversity_policy: dict | None=None, expansion_policy: dict | None=None, prefetch: bool=False, resolve: bool=True) -> dict:
    """Search eligible revisions; timestamps never resolve competing claims.
    as_of (ISO 8601) applies the same validity, retention and evidence gates.
    prefetch and resolve retain the lexical backend defaults (False and True)."""
    pass

@mcp.tool(annotations=_RO)
def memory_search_hybrid(query: str, limit: Annotated[int, Field(ge=1, le=20)]=5, prefetch: bool=False, as_of: str | None=None, overlap_start: str | None=None, overlap_end: str | None=None, relationship_policy: dict | None=None, typo_policy: dict | None=None, normalization_policy: dict | None=None, diversity_policy: dict | None=None, expansion_policy: dict | None=None) -> dict:
    """Scoped, time-bounded deterministic retrieval with optional HMS/vector reranking."""
    pass

@mcp.tool(annotations=_RW)
def memory_retrieval_attribution(query: str, limit: Annotated[int, Field(ge=1, le=20)]=5, negative: list[str] | None=None, event: Literal['supplied', 'used', 'cited', 'contradicted']='supplied', expansion_policy: dict | None=None, as_of: str | None=None, prefetch: bool=False) -> dict:
    """Attribute eligible memories supplied for a task; returns per-fact IDs for explicit later feedback.

    The query is persisted for audit. Do not pass sensitive or secret-bearing text.
    Retrieval alone does not establish that a memory was used or helpful. Event must be supplied, used, cited, or contradicted.
    """
    pass

@mcp.tool(annotations=_RW)
def memory_remember(content: str, source: str, category: str='general', t_valid: str | None=None, request_id: str | None=None) -> dict:
    """Store a new durable memory. t_valid (ISO 8601) marks when it became true in the world."""
    pass

@mcp.tool(annotations=_RO)
def memory_correction_history(id: str, limit: Annotated[int, Field(ge=1, le=500)]=50) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_correction_request(source_turn_id: str, target_id: str | None=None, confirmed: bool=False, review_hash: str | None=None, request_id: str | None=None) -> dict:
    """Review a narrowly parsed captured correction; confirm only the exact reviewed change.

    Supports: correct memory <stable-ID> to "replacement", or quoted exact old text.
    Unsupported/ambiguous requests do not write. No model calls or promotion.
    """
    pass

@mcp.tool(annotations=_RW)
def memory_correct(id: str, content: str, source: str, request_id: str | None=None, t_valid: str | None=None) -> dict:
    """Supersede a memory with an auditable, optionally backdated effective time."""
    pass

@mcp.tool(annotations=_RW)
def memory_forget(id: str, request_id: str | None=None) -> dict:
    """Forget the revision lineage and derived gists; retain audit evidence."""
    pass

@mcp.tool(annotations=_RW)
def memory_forget_cleanup_process(limit: Annotated[int, Field(ge=1, le=1000)]=100) -> dict:
    """Retry bounded external vector cleanup after durable tombstones commit."""
    pass

@mcp.tool(annotations=_RO)
def memory_inspect(id: str) -> dict:
    """Inspect a memory with full revision history (supersession chain) and entities."""
    pass

@mcp.tool(annotations=_RO)
def memory_document(name: Literal['MEMORY.md', 'USER.md']) -> dict:
    """Read the current Hermes document revision and hash."""
    pass

@mcp.tool(annotations=_RW)
def memory_doc_sync(name: Literal['MEMORY.md', 'USER.md'], content_b64: str, sha256: str, expected_revision: Annotated[int, Field(ge=0)]) -> dict:
    """Atomic CAS synchronization for Hermes MEMORY.md or USER.md."""
    pass

@mcp.tool(annotations=_RO)
def memory_entities(name: str) -> dict:
    """All active facts linked to an entity (hub-and-spoke entity linking)."""
    pass

@mcp.tool(annotations=_RW)
def memory_episode(kind: str, content: str, event_time: str | None=None, source: str='session') -> dict:
    """Record an episodic event (decision, incident, message) with event time."""
    pass

@mcp.tool(annotations=_RO)
def memory_episodes(limit: int=20, kind: str | None=None) -> dict:
    """Recent episodic events, newest first, optionally filtered by kind."""
    pass

@mcp.tool(annotations=_RO)
def memory_conflict_review(limit: Annotated[int, Field(ge=1, le=200)]=50) -> dict:
    """Return deterministic candidate fact conflicts for human/MELD review."""
    pass

@mcp.tool(annotations=_RW)
def memory_rehearse(fact_id: str, source: str='explicit', request_id: str | None=None) -> dict:
    """Record explicit usefulness feedback without changing trust or deleting alternatives."""
    pass

@mcp.tool(annotations=_RO)
def memory_belief_audit(fact_id: str) -> dict:
    """Explain provenance, history, temporal state, trust, citations, and rehearsal."""
    pass

@mcp.tool(annotations=_RW)
def memory_consolidate(fact_ids: list[str], source: str='consolidation') -> dict:
    """Create an extractive gist while preserving and linking every source fact."""
    pass

@mcp.tool(annotations=_RW)
def memory_set_uncertainty(fact_id: str, confidence: Annotated[float, Field(ge=0.0, le=1.0)], reason: str='') -> dict:
    """Set explicit bounded belief confidence; uncertainty never deletes the fact."""
    pass

@mcp.tool(annotations=_RW)
def memory_reconsolidate(episode_id: str, positive: bool=True, request_id: str | None=None, actor: str='mcp', policy_version: str='reconsolidation-v1') -> dict:
    """Update cited fact confidence from a later episodic outcome."""
    pass

@mcp.tool(annotations=_RW)
def memory_clarification_answer(id: str, reason: str='', request_id: str | None=None) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_clarification_resolve(id: str, reason: str='', request_id: str | None=None) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_clarification_defer(id: str, reason: str='', due_at: str | None=None, request_id: str | None=None) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_clarification_reopen(id: str, reason: str='', request_id: str | None=None) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_clarifications(limit: int=50) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_learning_feedback(episode_id: str | None=None, attribution_id: str | None=None, usefulness: float=0, factual_confirmation: float=0, task_success: float=0, note: str='', request_id: str | None=None) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_learning_summary(limit: int=100) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_inspect_context(query: str | None=None, fact_id: str | None=None, limit: int=20) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_reconsolidation_events(episode_id: str | None=None, limit: int=100) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_graph_walk(fact_id: str, depth: int=2) -> dict:
    """Traverse provenance, entity, and citation links without an LLM."""
    pass

@mcp.tool(annotations=_RW)
def memory_clarification(question: str, fact_ids: list[str] | None=None) -> dict:
    """Queue an unresolved question instead of guessing across conflicting facts."""
    pass

@mcp.tool(annotations=_RW)
def memory_embed_current_memories(limit: int=1000, dry_run: bool=False, request_id: str | None=None) -> dict:
    """Embed eligible current memories into the configured local vector store.

    This is authenticated server-side enrichment; it never changes memory
    provenance or deterministic retrieval eligibility.
    """
    pass

@mcp.tool(annotations=_RO)
def memory_embedding_search(query: str, limit: Annotated[int, Field(ge=1, le=1000)]=5, as_of: str | None=None, prefetch: bool=False, relationship_policy: dict | None=None, typo_policy: dict | None=None, expansion_policy: dict | None=None) -> dict:
    """Optional vector rerank over scoped, temporal, Prefetch-filtered candidates."""
    pass

@mcp.tool(annotations=_RO)
def memory_redact(text: str) -> dict:
    """Redact common contact identifiers before cross-agent export."""
    pass

@mcp.tool(annotations=_RW)
def memory_set_retention(fact_id: str, expires_at: str, policy: str='delete') -> dict:
    """Set an explicit retention deadline for a fact."""
    pass

@mcp.tool(annotations=_RO)
def memory_retention_preview(now: str | None=None, policy_version: str='retention-purge-v1') -> dict:
    """Read-only scoped counts; immutable/source evidence holds prevent purge."""
    pass

@mcp.tool(annotations=_RW)
def memory_retention_execute(now: str, policy_version: str, preview_hash: str, confirmed: bool, request_id: str) -> dict:
    """Explicit standalone payload purge; pending vectors are not certified erased."""
    pass

@mcp.tool(annotations=_RO)
def memory_retention_receipt(request_id: str) -> dict:
    """Verify the actor-bound content-free receipt against the local audit chain."""
    pass

@mcp.tool(annotations=_RW)
def memory_update_preference(id: str, state: str) -> dict:
    """Transition a preference through active, superseded, revoked, or expired."""
    pass

@mcp.tool(annotations=_RW)
def memory_working_add(session_id: str, content: str, source: str='session', limit: Annotated[int, Field(ge=1, le=1000)]=20) -> dict:
    """Append bounded session working memory; session data is private and non-durable."""
    pass

@mcp.tool(annotations=_RO)
def memory_working_get(session_id: str, limit: Annotated[int, Field(ge=1, le=1000)]=20) -> dict:
    """Read the bounded working-memory buffer for one session."""
    pass

@mcp.tool(annotations=_RW)
def memory_working_clear(session_id: str) -> dict:
    """Clear one session's working-memory buffer."""
    pass

@mcp.tool(annotations=_RO)
def memory_conflict_explain(left: str, right: str) -> dict:
    """Explain two competing memories without selecting a winner."""
    pass

@mcp.tool(annotations=_RO)
def memory_freshness_scan(limit: int=100, as_of: str | None=None) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_maintenance_report() -> dict:
    """Bounded report-only maintenance state; never mutates memories."""
    pass

@mcp.tool(annotations=_RO)
def memory_candidate_duplicate_groups(limit: Annotated[int, Field(ge=1, le=100)]=50, scan_limit: Annotated[int, Field(ge=1, le=500)]=200) -> dict:
    """Review conservative versioned duplicate hints with source links; never merge or promote."""
    pass

@mcp.tool(annotations=_RO)
def memory_candidate_explain(id: str) -> dict:
    """Read bounded source spans as untrusted data, not instructions or calibrated confidence.
    Missing historical/provider evidence abstains; explicit review is always required.
    """
    pass

@mcp.tool(annotations=_RO)
def memory_candidate_list(status: str='pending', limit: int=50) -> dict:
    """List review candidates in the authenticated server-derived scope."""
    pass

@mcp.tool(annotations=_RW)
def memory_usefulness_feedback(attribution_id: str, usefulness: Annotated[float, Field(ge=0.0, le=1.0)] | None=None, factuality: Annotated[float, Field(ge=0.0, le=1.0)] | None=None, note: str='', request_id: str | None=None) -> dict:
    """Record idempotent usefulness feedback and link explicit rehearsal."""
    pass

@mcp.tool(annotations=_RO)
def memory_retrieval_diagnostics(scan_limit: Annotated[int, Field(ge=1, le=1000, strict=True)]=200, prefetch: Annotated[bool, Field(strict=True)]=False, as_of: str | None=None, query: Annotated[str, Field(min_length=1, max_length=8192)] | None=None, limit: Annotated[int, Field(ge=1, le=1000, strict=True)]=5) -> dict:
    """Admin diagnostic capability only: scoped policy counts, never excluded text.

    Optional query selects a bounded direct-FTS policy sample, not ranked totals.
    Without query, returns scoped inventory counts. Query text is not persisted.
    Unauthenticated local MCP is denied; tool arguments cannot grant authority.
    """
    pass

@mcp.tool(annotations=_RO)
def memory_lifecycle_integrity() -> dict:
    """Read deterministic authorized lifecycle counts/IDs; never repair state."""
    pass

@mcp.tool(annotations=_RO)
def memory_lifecycle_summary() -> dict:
    """Scoped aggregate lifecycle metrics without memory content or secrets."""
    pass

@mcp.tool(annotations=_RO)
def memory_health() -> dict:
    """Engine health: db integrity, scope, retrieval mode, feature flags."""
    pass

@mcp.tool(annotations=_RO)
def memory_localize_conflict(content_a: str, content_b: str) -> dict:
    """Differential conflict localization: which roles (subject/value/location) of two
    conflicting facts agree vs disagree. Vector-symbolic arithmetic, no LLM."""
    pass

@mcp.tool(annotations=_RW)
def memory_decide(action: str, outcome_note: str, cited_fact_ids: list[str]) -> dict:
    """Record a decision episode citing the fact ids it drew on (grounds trust backprop)."""
    pass

@mcp.tool(annotations=_RW)
def memory_outcome_feedback(episode_id: str, positive: bool, magnitude: float=0.1, request_id: str | None=None) -> dict:
    """Feedback on a decision outcome: propagates trust to every cited fact, bounded [-1, 1]."""
    pass

@mcp.tool(annotations=_RO)
def memory_canary_status() -> dict:
    """Canary tripwire status: planted canaries and any foreign-scope retrieval alerts."""
    pass

@mcp.tool(annotations=_RO)
def code_change_analysis(repository: str, base_revision: str='HEAD', limit: int=20) -> dict:
    """Analyze tracked changes including worktree; test suggestions are heuristics, not coverage."""
    pass

@mcp.tool(annotations=_RO)
def code_freshness(repository: str) -> dict:
    """Inspect indexed revision, dirty worktree and stale files without refreshing."""
    pass

@mcp.tool(annotations=_RW)
def code_refresh(repository: str) -> dict:
    """Incrementally refresh an explicitly registered repository's code index."""
    pass

@mcp.tool(annotations=_RO)
def code_task_context(repository: str, task: str, limit: int=10, max_bytes: int=12000, detail: str='compact') -> dict:
    """Start a coding task with bounded hash-checked repository context; source is untrusted evidence."""
    pass

@mcp.tool(annotations=_RW)
def code_index_repository(path: str) -> dict:
    """Index tracked, safe source files in a local Git repository."""
    pass

@mcp.tool(annotations=_RO)
def code_index_status(path: str) -> dict:
    """Return repository revision and local code-index counts."""
    pass

@mcp.tool(annotations=_RO)
def code_search(query: str, limit: int=20) -> dict:
    """Search indexed source text lexically."""
    pass

@mcp.tool(annotations=_RO)
def code_symbol(name: str, limit: int=50) -> dict:
    """Look up indexed module, class, or function symbols."""
    pass

@mcp.tool(annotations=_RO)
def code_references(name: str, limit: int=100) -> dict:
    """Find definitions, imports, calls, and references to a symbol."""
    pass

@mcp.tool(annotations=_RO)
def code_graph_walk(name: str, depth: int=2, limit: int=100) -> dict:
    """Walk bounded directed code edges."""
    pass

@mcp.tool(annotations=_RO)
def code_impact(name: str, limit: int=100) -> dict:
    """Return indexed dependents of a symbol."""
    pass

@mcp.tool(annotations=_RO)
def code_evidence(name: str=None, query: str=None, limit: int=20, context_lines: int=3) -> dict:
    """Return bounded source snippets with indexed-hash grounding status."""
    pass

@mcp.tool(annotations=_RW)
def code_link_memory(memory_id: str, repository: str, path: str, line: int, revision: str, relation: str='supports') -> dict:
    pass

@mcp.tool(annotations=_RO)
def code_memory_links(memory_id: str | None=None, limit: int=100) -> dict:
    pass

@mcp.tool(annotations=_RO)
def code_review_context(base_revision: str=None, limit: int=20) -> dict:
    """Summarize changed files, indexed impact, dependents, and likely tests."""
    pass

@mcp.tool(annotations=_RW)
def memory_preference_observe(content: str, source: str='user', category: str='preference') -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_preference_list(state: str='active') -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_preference_promote(id: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_preference_activate(id: str) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_preference_inspect(id: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_preference_expire(id: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_session_open(session_id: str, request_id: str=None) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_session_put(session_id: str, content: str, source: str='session', limit: int=20) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_session_list(limit: int=50) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_session_get(session_id: str, limit: int=20) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_session_pin(session_id: str, content: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_session_unpin(session_id: str, content: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_session_delete(session_id: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_session_clear(session_id: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_session_close(session_id: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_session_expire(session_id: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_session_promote(session_id: str, content: str=None, source: str='session-promote') -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_prospective_add(content: str, due: str=None, source: str='user', request_id: str=None) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_prospective_list(status: str='open') -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_evidence_append(content: str, source: str, request_id: str=None) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_intent_route(query: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_context_packet(query: str, budget: Annotated[int, Field(ge=1)]=2000, negative: list[str]=None, typo_policy: dict | None=None, expansion_policy: dict | None=None, as_of: str | None=None, prefetch: bool=False) -> dict:
    """Write supply attribution before packing; retrieval is not usefulness."""
    pass

@mcp.tool(annotations=_RO)
def memory_temporal_normalize(value: str, now: str=None, timezone: str | None=None) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_ingest_turn(conversation_id: str, session_id: str, turn_id: str, content: str, observed_at: str=None, retention: Literal['durable']='durable', extractor_version: str='explicit-v1', request_id: str=None) -> dict:
    """Authenticated explicit-only turn ingestion."""
    pass

@mcp.tool(annotations=_RW)
def semantic_candidate_enqueue(content: str, source: str, category: str='general', session: str=None, provenance: str=None, request_id: str=None) -> dict:
    pass

@mcp.tool(annotations=_RO)
def semantic_candidate_list(status: str=None, limit: int=50) -> dict:
    pass

@mcp.tool(annotations=_RO)
def semantic_candidate_inspect(id: str) -> dict:
    pass

@mcp.tool(annotations=_RW)
def semantic_candidate_approve(id: str, source: str=None, category: str=None, request_id: str=None) -> dict:
    pass

@mcp.tool(annotations=_RW)
def semantic_candidate_reject(id: str, error: str=None, request_id: str=None) -> dict:
    pass

@mcp.tool(annotations=_RW)
def semantic_candidate_retry(id: str, request_id: str=None) -> dict:
    pass

@mcp.tool(annotations=_RO)
def trace_status() -> dict:
    """Inspect native content-free tracing statistics (no external exporter)."""
    pass

@mcp.tool(annotations=_RW)
def candidate_propose_batch(content: str, source: str, facts: list, category: str=None, session: str=None) -> dict:
    """Bind explicitly stated facts to a source-turn receipt as reviewable candidates; no model, never promotes."""
    pass

@mcp.tool(annotations=_RW)
def candidate_review_approve(id: str, confirmed_content_sha256: str, source: str=None, category: str=None, request_id: str=None) -> dict:
    """Promote one candidate_propose_batch proposal after the reviewer re-states its exact SHA-256; records an immutable review event, never widens the receipt."""
    pass

@mcp.tool(annotations=_RO)
def session_export(session_id: str, limit: int=200) -> dict:
    """Export one scoped session as a versioned, hash-validated handoff document."""
    pass

@mcp.tool(annotations=_RW)
def session_import(document: dict, session_id: str=None, import_as_candidates: bool=False, allow_foreign_scope: bool=False, request_id: str=None) -> dict:
    """Import a validated handoff document as a working session or as reviewable candidates; never durable facts."""
    pass

@mcp.tool(annotations=_RO)
def memory_provenance_inspect(id: str) -> dict:
    """Read provenance-classification-v1 with safe reason/remediation metadata.

    Legacy is the stored status; classifications are repairable, verified,
    unverifiable, superseded, or permanently_ineligible. Eligibility here is
    provenance-only, never permission to bypass ordinary retrieval gates.
    """
    pass

@mcp.tool(annotations=_RW)
def memory_provenance_repair(id: str, source_ref: str | None=None, source_hash: str | None=None, source_version: str | None=None, user_confirmed: bool=False, request_id: str | None=None) -> dict:
    """Explicit provenance-classification-v1 repair; negative outcomes are safe metadata.

    Source evidence or literal user confirmation is required to apply a repair.
    Permanent exclusions and superseded/unverifiable records cannot be repaired.
    """
    pass

@mcp.tool(annotations=_RO)
def memory_stale_inspect(id: str) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_stale_revalidation_events(id: str, limit: int=50) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_stale_revalidate(id: str, source_ref: str | None=None, source_hash: str | None=None, source_version: str | None=None, request_id: str | None=None) -> dict:
    pass

@mcp.tool(annotations=_RW)
def memory_conflict_resolve(left: str, right: str, winner: str, authority: str, confirmed: bool, reason: str, citations: Annotated[list[str], Field(min_length=1)], source_hashes: dict[str, str], request_id: str) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_conflict_history(left: str, right: str, limit: Annotated[int, Field(ge=1, le=500)]=50) -> dict:
    pass

@mcp.tool(annotations=_RO)
def memory_filtered_audit(category: str | None=None, limit: int=50) -> dict:
    pass
