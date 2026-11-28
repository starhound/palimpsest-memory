#!/usr/bin/env python3
"""Palimpsest MCP server: explicit memory tools over the tested Store/Service core."""
import argparse
import sys
from pathlib import Path
from typing import Annotated, Literal

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jsonschema import Draft202012Validator, validators
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from adapters.contract_parity import resolve_mcp_to_canon
from contracts.operations import ARGUMENT_METADATA, REFUSAL_ARGUMENT_METADATA, REGISTRY
from palimpsest.service import Service
from palimpsest.store import Store  # noqa: F401 - retained import seam for embedders/tests

# JSON Schema normally admits 1.0 as an integer; policy admission deliberately
# requires Python integers (and rejects bool). Do not coerce before dispatch.
_PolicyValidator = validators.extend(Draft202012Validator, type_checker=
    Draft202012Validator.TYPE_CHECKER.redefine('integer', lambda checker, value: type(value) is int))
_NESTED_POLICIES = frozenset({'relationship_policy', 'typo_policy', 'expansion_policy', 'diversity_policy', 'normalization_policy'})


def _nested_policy_schemas(name, *, refused=False):
    operation, _ = resolve_mcp_to_canon(name, REGISTRY)
    metadata = REFUSAL_ARGUMENT_METADATA if refused else ARGUMENT_METADATA
    return {field: node.to_schema() for field, node in metadata.get(operation, {}).items()
            if field in _NESTED_POLICIES}


class StrictFastMCP(FastMCP):
    """Do not silently discard caller-supplied identity or other extra fields."""

    def __init__(self, *args, **kwargs):
        import threading

        from adapters.mcp_execution import (
            ReadQueue,
            execution_limits,
            read_queue_limits,
            write_queue_limits,
        )
        workers, reads, writes = execution_limits()
        self._execution_read_queue = ReadQueue(*read_queue_limits())
        self._execution_write_queue = ReadQueue(*write_queue_limits())
        self._execution_slots = threading.BoundedSemaphore(workers)
        self._execution_reads = threading.BoundedSemaphore(reads)
        self._execution_writes = threading.BoundedSemaphore(writes)
        super().__init__(*args, **kwargs)

    def begin_execution_drain(self):
        """Terminally refuse pending/new canonical sync calls, not active work."""
        self._execution_read_queue.close()
        self._execution_write_queue.close()

    async def drain_execution(self, *, timeout_ms=1000):
        """Fence canonical sync admission; report idle, never cancel active work."""
        import anyio
        from adapters.mcp_execution import validate_drain_timeout
        validate_drain_timeout(timeout_ms)
        self.begin_execution_drain()
        with anyio.move_on_after(timeout_ms / 1000, shield=True):
            while not (self._execution_read_queue.idle() and
                       self._execution_write_queue.idle()):
                await anyio.sleep(0.01)
            return True
        return False

    def streamable_http_app(self, *, drain_on_exit=False, drain_timeout_ms=1000):
        """Opted-in exit fences admission and waits boundedly, never cancels tools."""
        from contextlib import asynccontextmanager
        import anyio
        from adapters.mcp_execution import validate_drain_timeout
        validate_drain_timeout(drain_timeout_ms)
        app = super().streamable_http_app()
        if not drain_on_exit:
            return app
        original_lifespan = app.router.lifespan_context
        active_requests = 0

        class ResponseDrainMiddleware:
            async def __call__(middleware, scope, receive, send):
                nonlocal active_requests
                if scope['type'] != 'http':
                    await middleware.app(scope, receive, send)
                    return
                active_requests += 1
                try:
                    await middleware.app(scope, receive, send)
                finally:
                    active_requests -= 1

            def __init__(middleware, app):
                middleware.app = app

        app.add_middleware(ResponseDrainMiddleware)

        @asynccontextmanager
        async def lifespan(application):
            async with original_lifespan(application) as state:
                try:
                    yield state
                finally:
                    deadline = anyio.current_time() + drain_timeout_ms / 1000
                    workers_idle = await self.drain_execution(timeout_ms=drain_timeout_ms)
                    # Worker occupancy ends before MCP serializes/sends its result.
                    # Keep its session task group alive until the HTTP continuation
                    # completes too, but do not start a second shutdown allowance.
                    if active_requests:
                        with anyio.move_on_after(max(0, deadline - anyio.current_time())):
                            while active_requests:
                                await anyio.sleep(0.01)
                    if not workers_idle or active_requests:
                        import logging
                        logging.getLogger(__name__).warning(
                            "MCP drain deadline reached; active outcomes remain unknown")

        app.router.lifespan_context = lifespan
        return app

    def add_tool(self, fn, *args, **kwargs):
        from adapters.contract_parity import MCP_COMPOUND_TOOLS
        from adapters.mcp_execution import offload
        name = (args[0] if args else kwargs.get('name')) or fn.__name__
        canonical, via = resolve_mcp_to_canon(name, REGISTRY)
        operations = MCP_COMPOUND_TOOLS[name] if via == 'compound' else (
            (canonical,) if canonical is not None else ())
        # Caller-facing annotations cannot turn a canonical mutation into a read.
        # Unknown custom tools keep the existing shared-only boundary.
        lane = None
        if operations:
            lane = self._execution_writes if any(
                REGISTRY[operation].mutating for operation in operations
            ) else self._execution_reads
        return super().add_tool(offload(fn, self._execution_slots, lane,
            read_queue=self._execution_read_queue,
            queued_read=lane is self._execution_reads,
            write_queue=self._execution_write_queue,
            queued_write=lane is self._execution_writes,
            retry_safe_refusal=lane is self._execution_reads), *args, **kwargs)

    async def list_tools(self):
        tools = await super().list_tools()
        # FastMCP may reuse schema dictionaries. Never mutate its cached models.
        tools = [tool.model_copy(deep=True) for tool in tools]
        for tool in tools:
            tool.inputSchema = dict(tool.inputSchema, additionalProperties=False)
            for field, schema in {**_nested_policy_schemas(tool.name),
                                  **_nested_policy_schemas(tool.name, refused=True)}.items():
                prop = tool.inputSchema['properties'][field]
                # Keep signature-derived omission/null/default semantics and titles.
                tool.inputSchema['properties'][field] = dict(prop,
                    anyOf=[schema, {'type': 'null'}])
            if tool.name in ('memory_engine_settings_read', 'memory_engine_settings_update'):
                operation, _ = resolve_mcp_to_canon(tool.name, REGISTRY)
                tool.inputSchema['properties'] = {k: v.to_schema() for k, v in ARGUMENT_METADATA[operation].items()}
        return tools

    async def call_tool(self, name, arguments):
        # FastMCP's generated Pydantic models otherwise ignore unknown fields.
        # Validate before conversion, without changing any public tool signature.
        tools = await self.list_tools()
        tool = next((tool for tool in tools if tool.name == name), None)
        if tool is not None and (not isinstance(arguments, dict) or
                set(arguments) - set(tool.inputSchema.get('properties', {}))):
            raise ToolError('unsupported tool argument; scope is server-controlled')
        try:
            if name in ('memory_engine_settings_read', 'memory_engine_settings_update'):
                if not _PolicyValidator(tool.inputSchema).is_valid(arguments):
                    raise ToolError('invalid bounded settings arguments')
                # Validate before Pydantic can coerce booleans/strings to numbers.
            for field, schema in _nested_policy_schemas(name).items():
                value = arguments.get(field)
                if value is not None and not _PolicyValidator(schema).is_valid(value):
                    raise ToolError(f'invalid bounded {field}')
            # Refusal-only fields deliberately reach the existing wrapper refusal,
            # not policy admission. Contextual/server validation remains authoritative.
            return await super().call_tool(name, arguments)
        except ToolError:
            if name in ('memory_engine_settings_read', 'memory_engine_settings_update'):
                raise ToolError('engine settings refused; reload this process state and check admin capability') from None
            if name == 'memory_retrieval_diagnostics':
                # FastMCP includes Pydantic input_value in validation errors.
                # Diagnostics must not echo query text or caller-supplied IDs,
                # including failures before the counts-only producer is reached.
                raise ToolError('retrieval diagnostics refused; check capability and bounded arguments') from None
            raise


from adapters.mcp_generated import register as _register_generated

mcp = StrictFastMCP("palimpsest")
_service = None

_RO = ToolAnnotations(readOnlyHint=True)
_RW = ToolAnnotations(readOnlyHint=False)

@mcp.tool(annotations=_RO)
def memory_audit_verify(checkpoint: dict | None = None, public_key: str | None = None) -> dict:
    """Verify the scoped audit chain and optionally an independently trusted checkpoint."""
    args = {}
    if checkpoint is not None: args['checkpoint'] = checkpoint
    if public_key is not None: args['public_key'] = public_key
    return get_service().dispatch('audit_verify', args)

memory_brain_map = _register_generated('memory_brain_map', mcp, lambda: get_service())

memory_capture_consent_inspect = _register_generated('memory_capture_consent_inspect', mcp, lambda: get_service())

memory_capture_consent_history = _register_generated('memory_capture_consent_history', mcp, lambda: get_service())

memory_capture_consent_set = _register_generated('memory_capture_consent_set', mcp, lambda: get_service())

memory_audit_checkpoint = _register_generated('memory_audit_checkpoint', mcp, lambda: get_service())

def get_service():
    global _service
    if _service is None:
        raise RuntimeError("service not initialized; use --db/--namespace/--workspace")
    return _service

# Source records retain the authenticated HTTP MCP principal through the same
# resolver as memory tools. Principal-less stdio access is refused by Service.
for _source_operation in ('knowledge_status', 'source_list', 'source_inspect',
                          'source_refresh_history',
                          'source_documents', 'source_document', 'source_search',
                          'source_upload_preview',
                          'source_memory_list', 'source_graph', 'source_memory_propose',
                          'source_policy_preview', 'source_policy_apply'):
    _source_name = 'memory_' + _source_operation
    globals()[_source_name] = _register_generated(_source_name, mcp, lambda: get_service())

for _bsc_proj_op in ('bsc_put_association', 'bsc_query_association', 'bsc_put_sequence',
                     'bsc_query_sequence', 'bsc_invalidate_projection',
                     'bsc_rebuild_projections', 'bsc_purge_expired', 'bsc_recover_projections'):
    _bsc_proj_name = 'memory_' + _bsc_proj_op
    globals()[_bsc_proj_name] = _register_generated(_bsc_proj_name, mcp, lambda: get_service())


@mcp.tool(annotations=_RO)
def memory_engine_settings_read() -> dict:
    """Read redacted effective settings of this process, not cluster/persistent configuration. Explicit principal required."""
    return get_service().dispatch('engine_settings_read', {})

@mcp.tool(annotations=_RW)
def memory_engine_settings_update(expected_version: str, changes: dict) -> dict:
    """Admin-only numeric timeout CAS for this process. Restart resets values; no endpoints, credentials, probes or backfill. Reload on stale version; never blindly replay."""
    return get_service().dispatch('engine_settings_update', {
        'expected_version': expected_version, 'changes': changes})

@mcp.tool(annotations=_RO)
def memory_search_page(
    query: str,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    cursor: str | None = None,
    as_of: str | None = None,
    prefetch: bool = False,
    resolve: bool = True,
    overlap_start: str | None = None,
    overlap_end: str | None = None,
    relationship_policy: dict | None = None,
    typo_policy: dict | None = None,
    expansion_policy: dict | None = None,
) -> dict:
    """Bounded lexical snapshot pages. Repeat identical arguments with next_cursor.
    Mutations, revocation or expiry may refuse the cursor; restart explicitly.
    This is not exhaustive hybrid/vector pagination. Interval filters are
    explicitly rejected; use memory_search or memory_search_hybrid instead."""
    from palimpsest.search_pagination import CursorError
    if expansion_policy is not None:
        from contracts.operations import UnsupportedArgument
        raise UnsupportedArgument('expansion_policy is not supported by search_page')
    if typo_policy is not None:
        from contracts.operations import UnsupportedArgument
        raise UnsupportedArgument('typo_policy is not supported by search_page')
    if relationship_policy is not None:
        from contracts.operations import UnsupportedArgument
        raise UnsupportedArgument('relationship_policy is not supported by search_page')
    try:
        return get_service().dispatch("search_page", {"query": query, "limit": limit,
            "cursor": cursor, "as_of": as_of, "prefetch": prefetch, "resolve": resolve,
            **({"overlap_start": overlap_start} if overlap_start is not None else {}),
            **({"overlap_end": overlap_end} if overlap_end is not None else {})})
    except CursorError as exc:
        # Preserve a machine-readable restart signal through MCP text envelopes
        # and Hermes rather than turning an invalid cursor into transport failure.
        return {"error": exc.as_error()}

@mcp.tool(annotations=_RO)
def memory_search(query: str, limit: Annotated[int, Field(ge=1, le=1000)] = 5, as_of: str | None = None,
                  overlap_start: str | None = None, overlap_end: str | None = None,
                  relationship_policy: dict | None = None, typo_policy: dict | None = None,
                  normalization_policy: dict | None = None, diversity_policy: dict | None = None,
                  expansion_policy: dict | None = None,
                  prefetch: bool = False, resolve: bool = True,
                  subject_id: str | None = None) -> dict:
    """Search eligible revisions; timestamps never resolve competing claims.
    as_of (ISO 8601) applies the same validity, retention and evidence gates.
    prefetch and resolve retain the lexical backend defaults (False and True)."""
    args = {"query": query, "limit": limit, "prefetch": prefetch, "resolve": resolve}
    if expansion_policy is not None:
        args['expansion_policy'] = expansion_policy
    if typo_policy is not None:
        args['typo_policy'] = typo_policy
    for key, value in (('normalization_policy', normalization_policy), ('diversity_policy', diversity_policy)):
        if value is not None:
            args[key] = value
    if relationship_policy is not None:
        args['relationship_policy'] = relationship_policy
    if overlap_start is not None:
        args["overlap_start"] = overlap_start
    if overlap_end is not None:
        args["overlap_end"] = overlap_end
    if as_of is not None:
        args["as_of"] = as_of
    if subject_id is not None:
        args["subject_id"] = subject_id
    return get_service().dispatch("search", args)

@mcp.tool(annotations=_RO)
def memory_search_hybrid(
    query: str,
    limit: Annotated[int, Field(ge=1, le=20)] = 5,
    prefetch: bool = False,
    as_of: str | None = None,
    overlap_start: str | None = None,
    overlap_end: str | None = None,
    relationship_policy: dict | None = None,
    typo_policy: dict | None = None,
    normalization_policy: dict | None = None,
    diversity_policy: dict | None = None,
    expansion_policy: dict | None = None,
    subject_id: str | None = None,
) -> dict:
    """Scoped, time-bounded deterministic retrieval with optional HMS/vector reranking."""
    return get_service().dispatch("search_hybrid", {
        "query": query, "limit": limit, "prefetch": prefetch, "as_of": as_of,
        **({'expansion_policy': expansion_policy} if expansion_policy is not None else {}),
        **({'typo_policy': typo_policy} if typo_policy is not None else {}),
        **({'normalization_policy': normalization_policy} if normalization_policy is not None else {}),
        **({'diversity_policy': diversity_policy} if diversity_policy is not None else {}),
        **({'relationship_policy': relationship_policy} if relationship_policy is not None else {}),
        **({"overlap_start": overlap_start} if overlap_start is not None else {}),
        **({"overlap_end": overlap_end} if overlap_end is not None else {}),
        **({"subject_id": subject_id} if subject_id is not None else {}),
    })

@mcp.tool(annotations=_RW)
def memory_retrieval_attribution(
    query: str,
    limit: Annotated[int, Field(ge=1, le=20)] = 5,
    negative: list[str] | None = None,
    event: Literal['supplied', 'used', 'cited', 'contradicted'] = 'supplied',
    expansion_policy: dict | None = None,
    as_of: str | None = None,
    prefetch: bool = False,
) -> dict:
    """Attribute eligible memories supplied for a task; returns per-fact IDs for explicit later feedback.

    The query is persisted for audit. Do not pass sensitive or secret-bearing text.
    Retrieval alone does not establish that a memory was used or helpful. Event must be supplied, used, cited, or contradicted.
    """
    args = {"query": query, "limit": limit, "event": event, "prefetch": prefetch}
    if negative is not None:
        args["negative"] = negative
    if expansion_policy is not None:
        args["expansion_policy"] = expansion_policy
    if as_of is not None:
        args["as_of"] = as_of
    return get_service().dispatch("retrieval_attribution", args)

@mcp.tool(annotations=_RW)
def memory_remember(content: str, source: str, category: str = "general", t_valid: str | None = None, request_id: str | None = None) -> dict:
    """Store a new durable memory. t_valid (ISO 8601) marks when it became true in the world."""
    args = {"content": content, "source": source, "category": category}
    if t_valid is not None:
        args["t_valid"] = t_valid
    if request_id is not None:
        args["request_id"] = request_id
    return get_service().dispatch("remember", args)

memory_correction_history = _register_generated('memory_correction_history', mcp, lambda: get_service())
memory_correction_batch = _register_generated('memory_correction_batch', mcp, lambda: get_service())


@mcp.tool(annotations=_RW)
def memory_correction_request(source_turn_id: str, target_id: str | None = None, confirmed: bool = False,
                              review_hash: str | None = None, request_id: str | None = None) -> dict:
    """Review a narrowly parsed captured correction; confirm only the exact reviewed change.

    Supports: correct memory <stable-ID> to "replacement", or quoted exact old text.
    Unsupported/ambiguous requests do not write. No model calls or promotion.
    """
    return get_service().dispatch('correction_request', dict(source_turn_id=source_turn_id,
        target_id=target_id, confirmed=confirmed, review_hash=review_hash, request_id=request_id))

@mcp.tool(annotations=_RW)
def memory_correct(id: str, content: str, source: str, request_id: str | None = None, t_valid: str | None = None) -> dict:
    """Supersede a memory with an auditable, optionally backdated effective time."""
    args = {"id": id, "content": content, "source": source}
    if request_id is not None:
        args["request_id"] = request_id
    if t_valid is not None:
        args["t_valid"] = t_valid
    return get_service().dispatch("correct", args)

@mcp.tool(annotations=_RW)
def memory_forget(id: str, request_id: str | None = None) -> dict:
    """Forget the revision lineage and derived gists; retain audit evidence."""
    args = {"id": id}
    if request_id is not None:
        args['request_id'] = request_id
    return get_service().dispatch("forget", args)

memory_forget_cleanup_process = _register_generated('memory_forget_cleanup_process', mcp, lambda: get_service())

memory_inspect = _register_generated('memory_inspect', mcp, lambda: get_service())

memory_document = _register_generated('memory_document', mcp, lambda: get_service())

memory_doc_sync = _register_generated('memory_doc_sync', mcp, lambda: get_service())

memory_entities = _register_generated('memory_entities', mcp, lambda: get_service())

@mcp.tool(annotations=_RW)
def memory_episode(kind: str, content: str, event_time: str | None = None, source: str = "session") -> dict:
    """Record an episodic event (decision, incident, message) with event time."""
    args = {"kind": kind, "content": content, "source": source}
    if event_time is not None:
        args["event_time"] = event_time
    return get_service().dispatch("episode", args)

@mcp.tool(annotations=_RO)
def memory_episodes(limit: int = 20, kind: str | None = None) -> dict:
    """Recent episodic events, newest first, optionally filtered by kind."""
    args = {"limit": limit}
    if kind is not None:
        args["kind"] = kind
    return get_service().dispatch("episodes", args)

memory_conflict_review = _register_generated('memory_conflict_review', mcp, lambda: get_service())

@mcp.tool(annotations=_RW)
def memory_rehearse(fact_id: str, source: str = "explicit", request_id: str | None = None) -> dict:
    """Record explicit usefulness feedback without changing trust or deleting alternatives."""
    args = {"fact_id": fact_id, "source": source}
    if request_id is not None:
        args["request_id"] = request_id
    return get_service().dispatch("rehearse", args)

memory_belief_audit = _register_generated('memory_belief_audit', mcp, lambda: get_service())

memory_consolidate = _register_generated('memory_consolidate', mcp, lambda: get_service())

memory_set_uncertainty = _register_generated('memory_set_uncertainty', mcp, lambda: get_service())

memory_reconsolidate = _register_generated('memory_reconsolidate', mcp, lambda: get_service())

memory_clarification_answer = _register_generated('memory_clarification_answer', mcp, lambda: get_service())
memory_clarification_resolve = _register_generated('memory_clarification_resolve', mcp, lambda: get_service())
@mcp.tool(annotations=_RW)
def memory_clarification_defer(id: str, reason: str = "", due_at: str | None = None, request_id: str | None = None) -> dict:
    args={"id":id,"reason":reason,"request_id":request_id}
    if due_at is not None: args["due_at"]=due_at
    return get_service().dispatch("clarification_defer", args)
memory_clarification_reopen = _register_generated('memory_clarification_reopen', mcp, lambda: get_service())
memory_clarifications = _register_generated('memory_clarifications', mcp, lambda: get_service())
@mcp.tool(annotations=_RW)
def memory_learning_feedback(episode_id: str | None = None, attribution_id: str | None = None, usefulness: float = 0, factual_confirmation: float = 0, task_success: float = 0, note: str = "", request_id: str | None = None) -> dict:
    return get_service().dispatch("learning_feedback", locals())
memory_learning_summary = _register_generated('memory_learning_summary', mcp, lambda: get_service())
@mcp.tool(annotations=_RO)
def memory_inspect_context(query: str | None = None, fact_id: str | None = None, limit: int = 20) -> dict:
    args={"limit":limit}
    if query is not None: args["query"]=query
    if fact_id is not None: args["fact_id"]=fact_id
    return get_service().dispatch("inspect_context", args)
@mcp.tool(annotations=_RO)
def memory_reconsolidation_events(episode_id: str | None = None, limit: int = 100) -> dict:
    args={"limit":limit}
    if episode_id is not None: args["episode_id"]=episode_id
    return get_service().dispatch("reconsolidation_events", args)

memory_graph_walk = _register_generated('memory_graph_walk', mcp, lambda: get_service())

@mcp.tool(annotations=_RW)
def memory_clarification(question: str, fact_ids: list[str] | None = None) -> dict:
    """Queue an unresolved question instead of guessing across conflicting facts."""
    return get_service().dispatch("enqueue_clarification", {"question": question, "fact_ids": fact_ids or []})

@mcp.tool(annotations=_RO)
def memory_bsc_sequence_recall(
    episode: Annotated[str, Field(min_length=1, max_length=256)],
    limit: Annotated[int, Field(ge=1, le=32)] = 32,
    prefetch: bool = False,
    from_position: Annotated[int, Field(ge=0, le=255, strict=True)] = 0,
) -> dict:
    """Read eligible literal 'episode | step:POSITION | value' evidence in position order; never inferred chronology or a completeness guarantee."""
    return get_service().dispatch('bsc_sequence_recall', {
        'episode': episode, 'limit': limit, 'prefetch': prefetch, 'from_position': from_position,
    })


@mcp.tool(annotations=_RO)
def memory_bsc_association_recall(
    subject: Annotated[str, Field(min_length=1, max_length=256)],
    relation: Annotated[str, Field(min_length=1, max_length=256)],
    limit: Annotated[int, Field(ge=1, le=32)] = 5,
    prefetch: bool = False,
) -> dict:
    """Read eligible explicit 'subject | relation | value' evidence; literal roles, not inferred semantics. Bounded non-exhaustive lookup."""
    return get_service().dispatch('bsc_association_recall', {
        'subject': subject, 'relation': relation, 'limit': limit, 'prefetch': prefetch,
    })


@mcp.tool(annotations=_RW)
def memory_bsc_rebuild(fact_ids: Annotated[list[Annotated[str, Field(min_length=1, max_length=128)]], Field(min_length=1, max_length=200)]) -> dict:
    """Explicitly project selected eligible facts; does not ingest or approve memory."""
    return get_service().dispatch('bsc_rebuild', {'fact_ids': fact_ids})


memory_embed_current_memories = _register_generated('memory_embed_current_memories', mcp, lambda: get_service())

@mcp.tool(annotations=_RO)
def memory_embedding_search(
    query: str,
    limit: Annotated[int, Field(ge=1, le=1000)] = 5,
    as_of: str | None = None,
    prefetch: bool = False,
    relationship_policy: dict | None = None,
    typo_policy: dict | None = None,
    expansion_policy: dict | None = None,
) -> dict:
    """Optional vector rerank over scoped, temporal, Prefetch-filtered candidates."""
    if expansion_policy is not None:
        from contracts.operations import UnsupportedArgument
        raise UnsupportedArgument('expansion_policy is not supported by embedding_search')
    if typo_policy is not None:
        from contracts.operations import UnsupportedArgument
        raise UnsupportedArgument('typo_policy is not supported by embedding_search')
    if relationship_policy is not None:
        from contracts.operations import UnsupportedArgument
        raise UnsupportedArgument('relationship_policy is not supported by embedding_search')
    return get_service().dispatch("embedding_search", {
        "query": query, "limit": limit, "as_of": as_of, "prefetch": prefetch,
    })

@mcp.tool(annotations=_RO)
def memory_redact(text: str) -> dict:
    """Redact common contact identifiers before cross-agent export."""
    return {"text": get_service().dispatch("redact", {"text": text})}

memory_set_retention = _register_generated('memory_set_retention', mcp, lambda: get_service())

memory_retention_preview = _register_generated('memory_retention_preview', mcp, lambda: get_service())

memory_retention_execute = _register_generated('memory_retention_execute', mcp, lambda: get_service())

memory_retention_receipt = _register_generated('memory_retention_receipt', mcp, lambda: get_service())

memory_update_preference = _register_generated('memory_update_preference', mcp, lambda: get_service())

memory_working_add = _register_generated('memory_working_add', mcp, lambda: get_service())

memory_working_get = _register_generated('memory_working_get', mcp, lambda: get_service())

memory_working_clear = _register_generated('memory_working_clear', mcp, lambda: get_service())

memory_conflict_explain = _register_generated('memory_conflict_explain', mcp, lambda: get_service())

memory_freshness_scan = _register_generated('memory_freshness_scan', mcp, lambda: get_service())


memory_maintenance_report = _register_generated('memory_maintenance_report', mcp, lambda: get_service())

memory_candidate_duplicate_groups = _register_generated('memory_candidate_duplicate_groups', mcp, lambda: get_service())

memory_candidate_explain = _register_generated('memory_candidate_explain', mcp, lambda: get_service())

memory_candidate_list = _register_generated('memory_candidate_list', mcp, lambda: get_service())

memory_usefulness_feedback = _register_generated('memory_usefulness_feedback', mcp, lambda: get_service())

memory_retrieval_diagnostics = _register_generated('memory_retrieval_diagnostics', mcp, lambda: get_service())

memory_lifecycle_integrity = _register_generated('memory_lifecycle_integrity', mcp, lambda: get_service())


memory_lifecycle_summary = _register_generated('memory_lifecycle_summary', mcp, lambda: get_service())

memory_search_capabilities = _register_generated('memory_search_capabilities', mcp, lambda: get_service())

memory_health = _register_generated('memory_health', mcp, lambda: get_service())

memory_localize_conflict = _register_generated('memory_localize_conflict', mcp, lambda: get_service())

memory_decide = _register_generated('memory_decide', mcp, lambda: get_service())

memory_outcome_feedback = _register_generated('memory_outcome_feedback', mcp, lambda: get_service())

@mcp.tool(annotations=_RO)
def memory_canary_status() -> dict:
    """Canary tripwire status: planted canaries and any foreign-scope retrieval alerts."""
    svc = get_service()
    canaries = svc.dispatch("canaries", {})
    alerts = svc.dispatch("canary_alerts", {})
    return {"canaries": canaries.get("results", canaries),
            "alerts": alerts.get("results", alerts)}



code_change_analysis = _register_generated('code_change_analysis', mcp, lambda: get_service())

code_freshness = _register_generated('code_freshness', mcp, lambda: get_service())

code_refresh = _register_generated('code_refresh', mcp, lambda: get_service())

code_project_overview = _register_generated('code_project_overview', mcp, lambda: get_service())

code_incoming_calls = _register_generated('code_incoming_calls', mcp, lambda: get_service())

code_outgoing_dependencies = _register_generated('code_outgoing_dependencies', mcp, lambda: get_service())

code_task_context = _register_generated('code_task_context', mcp, lambda: get_service())

code_index_repository = _register_generated('code_index_repository', mcp, lambda: get_service())

code_scope_preview = _register_generated('code_scope_preview', mcp, lambda: get_service())

code_untracked_preview = _register_generated('code_untracked_preview', mcp, lambda: get_service())

code_untracked_index = _register_generated('code_untracked_index', mcp, lambda: get_service())

code_repository_unregister_preview = _register_generated('code_repository_unregister_preview', mcp, lambda: get_service())

code_repository_unregister = _register_generated('code_repository_unregister', mcp, lambda: get_service())

code_revision_snapshots = _register_generated('code_revision_snapshots', mcp, lambda: get_service())

code_revision_compare = _register_generated('code_revision_compare', mcp, lambda: get_service())

code_architecture_preview = _register_generated('code_architecture_preview', mcp, lambda: get_service())

code_architecture_propose = _register_generated('code_architecture_propose', mcp, lambda: get_service())

code_index_status = _register_generated('code_index_status', mcp, lambda: get_service())

code_search = _register_generated('code_search', mcp, lambda: get_service())

code_symbol = _register_generated('code_symbol', mcp, lambda: get_service())

code_symbol_search = _register_generated('code_symbol_search', mcp, lambda: get_service())

code_references = _register_generated('code_references', mcp, lambda: get_service())

code_graph_walk = _register_generated('code_graph_walk', mcp, lambda: get_service())

code_impact = _register_generated('code_impact', mcp, lambda: get_service())

@mcp.tool(annotations=_RO)
def code_evidence(name: str = None, query: str = None, limit: int = 20, context_lines: int = 3) -> dict:
    """Return bounded source snippets with indexed-hash grounding status."""
    args = {"limit": limit, "context_lines": context_lines}
    if name is not None: args["name"] = name
    if query is not None: args["query"] = query
    return get_service().dispatch("code_evidence", args)

code_link_memory = _register_generated('code_link_memory', mcp, lambda: get_service())
@mcp.tool(annotations=_RO)
def code_memory_links(memory_id: str | None = None, limit: int = 100) -> dict:
    args={"limit":limit}
    if memory_id is not None: args["memory_id"]=memory_id
    return get_service().dispatch("code_memory_links", args)

@mcp.tool(annotations=_RO)
def code_review_context(base_revision: str = None, limit: int = 20) -> dict:
    """Summarize changed files, indexed impact, dependents, and likely tests."""
    args = {"limit": limit}
    if base_revision is not None: args["base_revision"] = base_revision
    return get_service().dispatch("code_review_context", args)


memory_preference_observe = _register_generated('memory_preference_observe', mcp, lambda: get_service())
memory_preference_list = _register_generated('memory_preference_list', mcp, lambda: get_service())
memory_preference_promote = _register_generated('memory_preference_promote', mcp, lambda: get_service())
memory_preference_activate = _register_generated('memory_preference_activate', mcp, lambda: get_service())
memory_preference_inspect = _register_generated('memory_preference_inspect', mcp, lambda: get_service())
memory_preference_expire = _register_generated('memory_preference_expire', mcp, lambda: get_service())
@mcp.tool(annotations=_RW)
def memory_session_open(session_id: str, request_id: str = None) -> dict:
    args={"session_id": session_id}
    if request_id is not None: args["request_id"]=request_id
    return get_service().dispatch("session_open", args)
memory_session_put = _register_generated('memory_session_put', mcp, lambda: get_service())
memory_session_list = _register_generated('memory_session_list', mcp, lambda: get_service())
memory_session_get = _register_generated('memory_session_get', mcp, lambda: get_service())
memory_session_pin = _register_generated('memory_session_pin', mcp, lambda: get_service())
memory_session_unpin = _register_generated('memory_session_unpin', mcp, lambda: get_service())
memory_session_delete = _register_generated('memory_session_delete', mcp, lambda: get_service())
memory_session_clear = _register_generated('memory_session_clear', mcp, lambda: get_service())
memory_session_close = _register_generated('memory_session_close', mcp, lambda: get_service())
memory_session_expire = _register_generated('memory_session_expire', mcp, lambda: get_service())
@mcp.tool(annotations=_RW)
def memory_session_promote(session_id: str, content: str = None, source: str = "session-promote") -> dict:
    args={"session_id":session_id,"source":source}
    if content is not None: args["content"]=content
    return get_service().dispatch("session_promote", args)
@mcp.tool(annotations=_RW)
def memory_prospective_add(content: str, due: str = None, source: str = "user", request_id: str = None) -> dict:
    args={"content":content,"due":due,"source":source}
    if request_id is not None: args["request_id"]=request_id
    return get_service().dispatch("prospective_add", args)
memory_prospective_list = _register_generated('memory_prospective_list', mcp, lambda: get_service())
@mcp.tool(annotations=_RW)
def memory_evidence_append(content: str, source: str, request_id: str = None) -> dict:
    args={"content":content,"source":source}
    if request_id is not None: args["request_id"]=request_id
    return get_service().dispatch("evidence_append", args)
memory_intent_route = _register_generated('memory_intent_route', mcp, lambda: get_service())
@mcp.tool(annotations=_RW)
def memory_context_packet(
    query: str,
    budget: Annotated[int, Field(ge=1)] = 2000,
    negative: list[str] = None,
    typo_policy: dict | None = None,
    expansion_policy: dict | None = None,
    as_of: str | None = None,
    prefetch: bool = False,
) -> dict:
    """Write supply attribution before packing; retrieval is not usefulness."""
    if typo_policy is not None:
        from contracts.operations import UnsupportedArgument
        raise UnsupportedArgument('typo_policy is not supported by context_packet')
    args = {"query":query,"budget":budget,"negative":negative or [],"prefetch":prefetch}
    if expansion_policy is not None:
        args["expansion_policy"] = expansion_policy
    if as_of is not None:
        args["as_of"] = as_of
    return get_service().dispatch("context_packet", args)
memory_temporal_normalize = _register_generated('memory_temporal_normalize', mcp, lambda: get_service())
@mcp.tool(annotations=_RW)
def memory_ingest_turn(
    conversation_id: str,
    session_id: str,
    turn_id: str,
    content: str,
    observed_at: str = None,
    retention: Literal['durable'] = 'durable',
    extractor_version: str = "explicit-v1",
    request_id: str = None,
) -> dict:
    """Authenticated explicit-only turn ingestion."""
    args={"conversation_id":conversation_id,"session_id":session_id,"turn_id":turn_id,"content":content,"retention":retention,"extractor_version":extractor_version}
    if observed_at is not None: args["observed_at"]=observed_at
    if request_id is not None: args["request_id"]=request_id
    return get_service().dispatch("ingest_turn", args)

@mcp.tool(annotations=_RW)
def semantic_candidate_enqueue(content: str, source: str, category: str = "general", session: str = None, provenance: str = None, request_id: str = None) -> dict:
    args={"content":content,"source":source,"category":category}
    for k,v in (("session",session),("provenance",provenance),("request_id",request_id)):
        if v is not None: args[k]=v
    return get_service().dispatch("candidate_enqueue", args)

@mcp.tool(annotations=_RO)
def semantic_candidate_list(status: str = None, limit: int = 50) -> dict:
    args={"limit":limit}
    if status is not None: args["status"]=status
    return get_service().dispatch("candidate_list", args)

semantic_candidate_inspect = _register_generated('semantic_candidate_inspect', mcp, lambda: get_service())
@mcp.tool(annotations=_RW)
def semantic_candidate_approve(id: str, source: str = None, category: str = None, request_id: str = None) -> dict:
    args={"id":id}
    for k,v in (("source",source),("category",category),("request_id",request_id)):
        if v is not None: args[k]=v
    return get_service().dispatch("candidate_approve", args)
@mcp.tool(annotations=_RW)
def semantic_candidate_reject(id: str, error: str = None, request_id: str = None) -> dict:
    args={"id":id}
    for k,v in (("error",error),("request_id",request_id)):
        if v is not None: args[k]=v
    return get_service().dispatch("candidate_reject", args)
@mcp.tool(annotations=_RW)
def semantic_candidate_retry(id: str, request_id: str = None) -> dict:
    args={"id":id}
    if request_id is not None: args["request_id"]=request_id
    return get_service().dispatch("candidate_retry", args)

trace_status = _register_generated('trace_status', mcp, lambda: get_service())

@mcp.tool(annotations=_RW)
def candidate_propose_batch(content: str, source: str, facts: list, category: str = None, session: str = None) -> dict:
    """Bind explicitly stated facts to a source-turn receipt as reviewable candidates; no model, never promotes."""
    args={'content':content,'source':source,'facts':facts}
    if category is not None: args['category']=category
    if session is not None: args['session']=session
    return get_service().dispatch('candidate_propose_batch',args)

@mcp.tool(annotations=_RW)
def candidate_review_approve(id: str, confirmed_content_sha256: str, source: str = None, category: str = None, request_id: str = None) -> dict:
    """Promote one candidate_propose_batch proposal after the reviewer re-states its exact SHA-256; records an immutable review event, never widens the receipt."""
    args={'id':id,'confirmed_content_sha256':confirmed_content_sha256}
    for k,v in (('source',source),('category',category),('request_id',request_id)):
        if v is not None: args[k]=v
    return get_service().dispatch('candidate_review_approve',args)

session_export = _register_generated('session_export', mcp, lambda: get_service())
session_export_select = _register_generated('session_export_select', mcp, lambda: get_service())
session_signature_verify = _register_generated('session_signature_verify', mcp, lambda: get_service())
session_import_preview = _register_generated('session_import_preview', mcp, lambda: get_service())

@mcp.tool(annotations=_RW)
def session_import(document: dict, session_id: str = None, import_as_candidates: bool = False, allow_foreign_scope: bool = False, request_id: str = None, expected_preview_sha256: str = None) -> dict:
    """Import a validated handoff document as a working session or as reviewable candidates; never durable facts."""
    args={'document':document,'import_as_candidates':import_as_candidates,'allow_foreign_scope':allow_foreign_scope}
    if session_id is not None: args['session_id']=session_id
    if request_id is not None: args['request_id']=request_id
    if expected_preview_sha256 is not None: args['expected_preview_sha256']=expected_preview_sha256
    return get_service().dispatch('session_import',args)

def main():
    global _service
    ap = argparse.ArgumentParser(prog="palimpsest-mcp")
    ap.add_argument("--db", default=str(Path.home() / ".local/share/palimpsest/memory.sqlite3"))
    ap.add_argument("--namespace", default="cloud-hermes/default")
    ap.add_argument("--workspace", default="global")
    args = ap.parse_args()
    _service = Service.open_database(args.db, namespace=args.namespace, workspace=args.workspace)
    mcp.run()

memory_provenance_inspect = _register_generated('memory_provenance_inspect', mcp, lambda: get_service())

@mcp.tool(annotations=_RW)
def memory_provenance_repair(id: str, source_ref: str | None = None, source_hash: str | None = None, source_version: str | None = None, user_confirmed: bool = False, request_id: str | None = None) -> dict:
    """Explicit provenance-classification-v1 repair; negative outcomes are safe metadata.

    Source evidence or literal user confirmation is required to apply a repair.
    Permanent exclusions and superseded/unverifiable records cannot be repaired.
    """
    args = {"id": id, "source_ref": source_ref, "source_hash": source_hash, "source_version": source_version, "user_confirmed": user_confirmed}
    if request_id is not None:
        args["request_id"] = request_id
    return get_service().dispatch("provenance_repair", args)

memory_stale_inspect = _register_generated('memory_stale_inspect', mcp, lambda: get_service())

memory_stale_revalidation_events = _register_generated('memory_stale_revalidation_events', mcp, lambda: get_service())


@mcp.tool(annotations=_RW)
def memory_stale_revalidate(id: str, source_ref: str | None = None, source_hash: str | None = None, source_version: str | None = None, request_id: str | None = None) -> dict:
    args = {"id":id,"source_ref":source_ref,"source_hash":source_hash,"source_version":source_version}
    if request_id is not None:
        args["request_id"] = request_id
    return get_service().dispatch("stale_revalidate", args)

@mcp.tool(annotations=_RW)
def memory_conflict_resolve(left: str, right: str, winner: str, authority: str, confirmed: bool, reason: str, citations: Annotated[list[str], Field(min_length=1)], source_hashes: dict[str, str], request_id: str) -> dict:
    args = {"left":left,"right":right,"winner":winner,"authority":authority,"confirmed":confirmed,"reason":reason,"citations":citations,"source_hashes":source_hashes}
    if request_id is not None:
        args["request_id"] = request_id
    return get_service().dispatch("conflict_resolve", args)

memory_conflict_history = _register_generated('memory_conflict_history', mcp, lambda: get_service())

memory_filtered_audit = _register_generated('memory_filtered_audit', mcp, lambda: get_service())

memory_native_tls_inspect = _register_generated('memory_native_tls_inspect', mcp, lambda: get_service())

memory_representations = _register_generated('memory_representations', mcp, lambda: get_service())
memory_entity_identity_preview = _register_generated('memory_entity_identity_preview', mcp, lambda: get_service())
memory_entity_identity_link = _register_generated('memory_entity_identity_link', mcp, lambda: get_service())
memory_entity_identity_revoke = _register_generated('memory_entity_identity_revoke', mcp, lambda: get_service())


if __name__ == "__main__":
    main()
