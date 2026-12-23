"""Explicit retirement registry for former upstream integrations.

Palimpsest 0.6 removed every external engine bridge (CodeGraph, HolographicMemory
HMS, Promptfoo, Langfuse, OpenMemory, Graphiti, Mem0).  Nothing here executes an
upstream engine, spawns a process or opens a socket.  The registry exists so that
callers of the old operation names, environment variables and scripts receive a
clear, versioned refusal pointing at the native replacement instead of a silent
success, an ``unknown operation`` error, or a fabricated result.

Stored data produced by the former integrations (``code_upstream_backends`` rows,
``source_turns`` receipts with ``mem0ai-*`` extractor versions, candidates with
``openmemory:`` sources, ``hms-import:*`` provenance) is preserved and still
classified by the existing capture-consent and provenance code.
"""
from dataclasses import dataclass

RETIRED_IN = '0.6.0'


class RetiredIntegration(ValueError):
    """A former upstream integration was requested; it is no longer available."""
    code = 'retired_integration'
    status = 410

    def __init__(self, name, *, replacement, reason=None):
        self.integration = name
        self.replacement = replacement
        self.reason = reason
        detail = f'{name} integration was retired in Palimpsest {RETIRED_IN}; use {replacement}'
        if reason:
            detail += f' ({reason})'
        super().__init__(detail)


@dataclass(frozen=True)
class Retirement:
    integration: str
    replacement: str
    native_operations: tuple = ()
    removed_modules: tuple = ()
    removed_environment: tuple = ()
    reason: str = ''


RETIREMENTS = {
    'codegraph': Retirement(
        'CodeGraph', 'the native code index (code_index_repository, code_task_context, code_search)',
        native_operations=('code_index_repository', 'code_task_context', 'code_search', 'code_graph_walk'),
        removed_modules=('palimpsest.upstream', 'palimpsest.upstream_bridge.cjs', 'integrations/node'),
        removed_environment=('PALIMPSEST_CODE_BACKEND', 'PALIMPSEST_NODE', 'PALIMPSEST_NODE_MODULES', 'PALIMPSEST_INTEGRATION_CACHE'),
        reason='no Node subprocess or snapshot copy on the code-context path'),
    'hms': Retirement(
        'HolographicMemory (HMS)', 'the native deterministic hybrid retrieval (fts5+bsc+entity) via search and search_hybrid',
        native_operations=('search', 'search_hybrid', 'search_page'),
        removed_modules=('palimpsest.upstream',),
        removed_environment=('PALIMPSEST_MEMORY_BACKEND', 'PALIMPSEST_HMS_MODULE', 'PALIMPSEST_UPSTREAM_WORKER'),
        reason='no long-lived Node/N-API worker on the retrieval hot path'),
    'promptfoo': Retirement(
        'Promptfoo', 'the native paired contract benchmark (palimpsest.contract_benchmark, scripts/evaluate_contracts.py)',
        removed_modules=('palimpsest.promptfoo_eval', 'scripts/evaluate_promptfoo.py', 'evaluation/promptfoo'),
        removed_environment=('PROMPTFOO_BIN',),
        reason='the rubric is evaluated in Python with no CLI, npm or model API'),
    'langfuse': Retirement(
        'Langfuse', 'native content-free tracing (trace_status)',
        native_operations=('trace_status',),
        removed_modules=('palimpsest.langfuse_tracing',),
        removed_environment=('PALIMPSEST_LANGFUSE_ENABLED', 'PALIMPSEST_LANGFUSE_UNREDACTED', 'LANGFUSE_HOST', 'LANGFUSE_BASEURL', 'LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY'),
        reason='no OpenTelemetry exporter or cloud UI; local structured statistics only'),
    'openmemory': Retirement(
        'OpenMemory', 'native session handoff documents (session_export, session_import)',
        native_operations=('session_export', 'session_import'),
        removed_modules=('palimpsest.openmemory',),
        removed_environment=('PALIMPSEST_BUN_BIN', 'PALIMPSEST_OPENMEMORY_CLI'),
        reason='no bun/TypeScript CLI sandbox; versioned JSON with hash and scope validation'),
    'graphiti': Retirement(
        'Graphiti', 'native typed relationships with temporal evidence (graph_walk, search with relationship_policy and overlap filters, temporal_normalize)',
        native_operations=('graph_walk', 'search', 'search_hybrid', 'temporal_normalize'),
        removed_modules=('palimpsest.graphiti_graph',),
        removed_environment=('GRAPHITI_NEO4J_URI', 'GRAPHITI_NEO4J_USER', 'GRAPHITI_NEO4J_PASSWORD', 'PALIMPSEST_GRAPHITI_LLM_URL', 'PALIMPSEST_GRAPHITI_API_KEY'),
        reason='no Neo4j projection or LLM entity extraction; the SQLite store is the only graph'),
    'mem0': Retirement(
        'Mem0', 'explicit receipt-bound candidate capture (ingest_turn, candidate_propose_batch, candidate_review_approve, candidate_enqueue, candidate_approve)',
        native_operations=('ingest_turn', 'candidate_propose_batch', 'candidate_review_approve', 'candidate_enqueue', 'candidate_approve'),
        removed_modules=('palimpsest.mem0_extractor',),
        removed_environment=('PALIMPSEST_MEM0_REMOTE_URL', 'PALIMPSEST_MEM0_API_KEY', 'PALIMPSEST_MEM0_MODEL', 'PALIMPSEST_MEM0_EMBEDDING_MODEL', 'PALIMPSEST_MEM0_RESPONSE_FORMAT'),
        reason='no model-driven extraction; candidates must be explicitly stated by the caller and stay proposals'),
}

# Former public operation names -> (integration, replacement operations).
RETIRED_OPERATIONS = {
    'langfuse_status': ('langfuse', ('trace_status',)),
    'openmemory_status': ('openmemory', ('session_export', 'session_import')),
    'session_port': ('openmemory', ('session_export', 'session_import')),
    'graphiti_status': ('graphiti', ('graph_walk', 'research_health')),
    'temporal_graph_sync': ('graphiti', ('graph_walk',)),
    'temporal_graph_query': ('graphiti', ('search', 'graph_walk')),
    'temporal_graph_rebuild': ('graphiti', ('graph_walk',)),
    'mem0_extract_candidates': ('mem0', ('ingest_turn', 'candidate_propose_batch')),
}

# Environment selectors that used to switch the engine onto an upstream path.
RETIRED_ENVIRONMENT = {
    'PALIMPSEST_MEMORY_BACKEND': ('hms', {'hms'}),
    'PALIMPSEST_CODE_BACKEND': ('codegraph', {'codegraph'}),
}


def retirement(name):
    return RETIREMENTS[name]


def refuse(name, reason=None):
    item = RETIREMENTS[name]
    raise RetiredIntegration(item.integration, replacement=item.replacement, reason=reason or item.reason)


def check_environment(environ):
    """Raise for retired backend selectors that still ask for an upstream engine.

    Unset selectors and the native values ('deterministic', 'legacy', 'native')
    are accepted so existing deployments that never enabled an upstream engine
    keep working unchanged.
    """
    for variable, (name, retired_values) in RETIRED_ENVIRONMENT.items():
        value = environ.get(variable)
        if value is not None and value.strip().lower() in retired_values:
            refuse(name, reason=f'{variable}={value!r} selects a retired upstream engine; unset it')


def describe():
    """Content-free inventory for documentation, health and tests."""
    return {
        'retired_in': RETIRED_IN,
        'integrations': {key: {'integration': r.integration, 'replacement': r.replacement,
                               'native_operations': list(r.native_operations),
                               'removed_modules': list(r.removed_modules),
                               'removed_environment': list(r.removed_environment)}
                         for key, r in RETIREMENTS.items()},
        'operations': {op: {'integration': name, 'replacement_operations': list(ops)}
                       for op, (name, ops) in RETIRED_OPERATIONS.items()},
    }
