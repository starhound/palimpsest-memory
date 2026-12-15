"""Canonical operation contract for every Palimpsest adapter.

This module is intentionally dependency-free.  Adapters may add presentation
fields, but operation names, aliases, argument validation, authorization
classification, and error codes are defined here once.
"""
from dataclasses import dataclass

class ContractError(ValueError):
    code = "invalid_request"
    status = 400
    def __init__(self, message, *, code=None):
        super().__init__(message)
        if code is not None:
            self.code = code

class UnknownOperation(ContractError):
    code = "unknown_operation"
class UnsupportedArgument(ContractError):
    code = "unsupported_argument"
class MissingArgument(ContractError):
    code = "missing_argument"
class ContractPermissionError(PermissionError):
    code = "principal_required"
    status = 401
class AuthorizationError(PermissionError):
    code = "forbidden"
    status = 403
class SemanticContractError(ContractError):
    """A contract refusal transported as a structured MCP semantic error."""
    semantic_envelope = True
    status = 403
class RequestDenied(SemanticContractError):
    code = "request_denied"
class ConflictError(SemanticContractError):
    code = "conflict"
    status = 409
class NotFoundError(SemanticContractError):
    code = "not_found"
    status = 404
class IdempotencyConflict(ContractError):
    code = "idempotency_conflict"
    status = 409
class RetiredOperation(ContractError):
    """A former upstream-integration operation. Named explicitly so callers get a
    versioned refusal pointing at the native replacement, never a silent success."""
    code = "retired_operation"
    status = 410

# Former public operations backed by removed upstream engines -> (integration, native replacement ops).
RETIRED_OPERATIONS = {
    'langfuse_status': ('Langfuse', ('trace_status',)),
    'openmemory_status': ('OpenMemory', ('session_export', 'session_import')),
    'session_port': ('OpenMemory', ('session_export', 'session_import')),
    'graphiti_status': ('Graphiti', ('graph_walk', 'research_health')),
    'temporal_graph_sync': ('Graphiti', ('graph_walk',)),
    'temporal_graph_query': ('Graphiti', ('search', 'graph_walk')),
    'temporal_graph_rebuild': ('Graphiti', ('graph_walk',)),
    'mem0_extract_candidates': ('Mem0', ('ingest_turn', 'candidate_propose_batch')),
}
RETIRED_IN = '0.6.0'

@dataclass(frozen=True)
class Operation:
    name: str
    args: frozenset = frozenset()
    required: frozenset = frozenset()
    mutating: bool = False
    principal_required: bool = True
    idempotent: bool = False
    permission: str = "read"
    owner: str = "store"
    handler: str = ""
    principal_arg: str | None = None
    result_key: str | None = None
    audit_owner: str = "none"
    error_audit: str = "service"
    redact_audit: bool = False

# The args sets are the compatibility contract.  Required fields are only the
# fields whose absence cannot have a meaningful legacy default.
_RAW = {
 'search_capabilities': (set(),set(),False,True),
 'bsc_sequence_recall': ({'episode','limit','prefetch','from_position'},{'episode'},False,True),
 'bsc_association_recall': ({'subject','relation','limit','prefetch'},{'subject','relation'},False,True),
 'bsc_rebuild': ({'fact_ids'},{'fact_ids'},True,True),
 'ingest_turn': ({'conversation_id','session_id','turn_id','content','observed_at','retention','extractor_version','request_id'},{'conversation_id','session_id','turn_id','content'},True,True),
 'health': (set(),set(),False,False), 'lifecycle_summary': (set(),set(),False,True), 'trace_status': (set(),set(),False,False), 'session_export': ({'session_id','limit'},{'session_id'},False,True), 'session_import_preview': ({'document','session_id','import_as_candidates','allow_foreign_scope','request_id'},{'document'},False,True), 'session_import': ({'document','session_id','import_as_candidates','allow_foreign_scope','request_id','expected_preview_sha256'},{'document'},True,True), 'conflict_explain': ({'left','right'},{'left','right'},False,True), 'maintenance_report': (set(),set(),False,True), 'credential_create': ({'agent','deployment','workspace','role'},{'agent','deployment','workspace','role'},True,True), 'credential_rotate': ({'credential_id'},{'credential_id'},True,True), 'credential_revoke': ({'credential_id'},{'credential_id'},True,True), 'credential_list': (set(),set(),False,True), 'candidate_enqueue': ({'content','source','category','agent','deployment','session','provenance','expires_at','request_id','source_turn_id'},{'content','source'},True,True), 'candidate_list': ({'status','limit'},set(),False,True), 'candidate_inspect': ({'id'},{'id'},False,True), 'candidate_approve': ({'id','source','category','request_id'},{'id'},True,True), 'candidate_review_preview': ({'id'},{'id'},True,True), 'candidate_review_approve': ({'id','confirmed_content_sha256','source','category','request_id','review_envelope_sha256','expected_revision'},{'id','confirmed_content_sha256'},True,True), 'candidate_reject': ({'id','error','request_id','review_envelope_sha256','expected_revision'},{'id'},True,True), 'candidate_retry': ({'id','request_id'},{'id'},True,True), 'candidate_worker_run': ({'limit','provider'},set(),True,True), 'candidate_propose_batch': ({'content','source','facts','category','agent','deployment','session'},{'content','source','facts'},True,True), 'audit_list': ({'limit','since','operation'},set(),False,True), 'relay_status': (set(),set(),False,True),
 'bsc_put_association': ({'subject','relation','value','role','memory_id','dimensions','expires_at','request_id'},{'subject','relation','value'},True,True),
 'bsc_query_association': ({'subject','relation','candidates','role','dimensions'},{'subject','relation','candidates'},False,True),
 'bsc_put_sequence': ({'items','memory_id','dimensions','expires_at','request_id'},{'items'},True,True),
 'bsc_query_sequence': ({'sequence','dimensions'},{'sequence'},False,True),
 'bsc_invalidate_projection': ({'projection_id','memory_id','document_name','request_id'},set(),True,True),
 'bsc_rebuild_projections': ({'scope','request_id'},set(),True,True),
 'bsc_purge_expired': ({'request_id'},set(),True,True),
 'bsc_recover_projections': ({'projection_id','memory_id','request_id'},set(),True,True),
 'evaluate': ({'commit'},set(),False,False), 'backup': ({'source','destination'},{'source','destination'},True,False), 'restore': ({'backup','destination'},{'backup','destination'},True,False), 'integrity_check': ({'path'},{'path'},False,False),
 'search': ({'query','limit','prefetch','as_of','resolve','overlap_start','overlap_end','relationship_policy','diversity_policy','normalization_policy','typo_policy','expansion_policy','subject_id'},{'query'},False,True),
 'search_page': ({'query','limit','cursor','prefetch','as_of','resolve','overlap_start','overlap_end','relationship_policy','typo_policy','expansion_policy'},{'query'},False,True),
 'search_hybrid': ({'query','limit','resolve','prefetch','as_of','overlap_start','overlap_end','relationship_policy','diversity_policy','normalization_policy','typo_policy','expansion_policy','subject_id','include_evidence_references'},{'query'},False,True),
 'remember': ({'content','source','category','request_id','t_valid','entities','visibility','memory_type','preference_state','owner_agent','owner_deployment'},{'content','source'},True,True),
 'update_preference': ({'id','state'},{'id','state'},True,True),
 'preference_observe': ({'content','source','category'},{'content'},True,True), 'preference_list': ({'state'},set(),False,True), 'preference_promote': ({'id'},{'id'},True,True), 'preference_activate': ({'id'},{'id'},True,True), 'preference_inspect': ({'id'},{'id'},False,True), 'preference_expire': ({'id'},{'id'},True,True),
 'session_open': ({'session_id','request_id'},{},True,True), 'session_put': ({'session_id','content','source','limit'},{'session_id','content'},True,True), 'session_list': ({'limit','session_id'},set(),False,True), 'session_get': ({'session_id','limit'},{'session_id'},False,True), 'session_pin': ({'session_id','content'},{'session_id','content'},True,True), 'session_unpin': ({'session_id','content'},{'session_id','content'},True,True), 'session_delete': ({'session_id'},{'session_id'},True,True), 'session_clear': ({'session_id'},{'session_id'},True,True), 'session_close': ({'session_id'},{'session_id'},True,True), 'session_expire': ({'session_id'},{'session_id'},True,True), 'session_promote': ({'session_id','content','source'},{'session_id'},True,True),
 'working_memory_add': ({'session_id','content','source','limit'},{'session_id','content'},True,True), 'working_memory_get': ({'session_id','limit'},{'session_id'},False,True), 'working_memory_clear': ({'session_id'},{'session_id'},True,True),
 'correction_history': ({'id','limit'},{'id'},False,True), 'inspect': ({'id'},{'id'},False,True), 'correct': ({'id','content','source','request_id','t_valid'},{'id','content','source'},True,True), 'forget': ({'id'},{'id'},True,True), 'document': ({'name'},{'name'},False,True), 'doc_sync': ({'name','content_b64','sha256','expected_revision'},{'name','content_b64','sha256','expected_revision'},True,True), 'entity_facts': ({'name'},{'name'},False,True),
 'decide': ({'action','outcome_note','cited_fact_ids','kind','event_time'},{'action','outcome_note','cited_fact_ids'},True,True), 'outcome_feedback': ({'episode_id','positive','magnitude','request_id'},{'episode_id','positive'},True,True), 'fact_trust': ({'fact_id'},{'fact_id'},False,True), 'rehearse': ({'fact_id','source','request_id'},{'fact_id'},True,True), 'belief_audit': ({'fact_id'},{'fact_id'},False,True), 'plant_canary': (set(),set(),True,True), 'canary_alerts': (set(),set(),False,True), 'canaries': (set(),set(),False,True),
 'localize_conflict': ({'content_a','content_b'},{'content_a','content_b'},False,False), 'episode': ({'kind','content','event_time','source'},{'kind','content'},True,True), 'episodes': ({'limit','kind'},set(),False,True), 'list_facts': (set(),set(),False,True), 'conflict_review': ({'limit'},set(),False,True), 'consolidate': ({'fact_ids','source'},{'fact_ids'},True,True), 'set_uncertainty': ({'fact_id','confidence','reason'},{'fact_id','confidence'},True,True), 'get_uncertainty': ({'fact_id'},{'fact_id'},False,True), 'reconsolidate': ({'episode_id','positive','request_id','actor','policy_version'},{'episode_id'},True,True), 'reconsolidation_events': ({'episode_id','limit'},set(),False,True), 'graph_walk': ({'fact_id','depth'},{'fact_id'},False,True), 'enqueue_clarification': ({'question','fact_ids','priority','due_at','reason','links','request_id'},{'question'},True,True), 'clarifications': ({'limit'},set(),False,True), 'embedding_search': ({'query','limit','as_of','prefetch'},{'query'},False,True), 'embed_current_memories': ({'limit','dry_run','request_id'},{'limit'},True,True), 'merge_agents': ({'target_facts','source_facts'},{'target_facts','source_facts'},True,True), 'redact': ({'text'},{'text'},False,False), 'set_retention': ({'fact_id','expires_at','policy'},{'fact_id','expires_at'},True,True), 'purge_expired': ({'now'},set(),True,True), 'research_health': (set(),set(),False,True), 'clarification_answer': ({'id','reason','request_id'},{'id'},True,True), 'clarification_resolve': ({'id','reason','request_id'},{'id'},True,True), 'clarification_defer': ({'id','reason','due_at','request_id'},{'id'},True,True), 'clarification_reopen': ({'id','reason','request_id'},{'id'},True,True), 'learning_feedback': ({'episode_id','attribution_id','usefulness','factual_confirmation','task_success','note','request_id'},set(),True,True), 'learning_summary': ({'limit'},set(),False,True), 'inspect_context': ({'query','fact_id','limit'},set(),False,True),
 'code_change_analysis': ({'repository','base_revision','limit'},{'repository'},False,True),
 'code_freshness': ({'repository'},{'repository'},False,True), 'code_refresh': ({'repository'},{'repository'},True,True),
 'code_project_overview': ({'repository','limit','max_bytes'},{'repository'},False,True),
 'code_scope_preview': ({'path'},{'path'},False,True),
 'code_untracked_preview': ({'repository','offset','limit','preview_token'},{'repository'},False,True),
 'code_untracked_index': ({'repository','untracked_paths','preview_token'},{'repository','untracked_paths','preview_token'},True,True),
 'code_revision_snapshots': ({'path','limit'},{'path'},False,True),
 'code_revision_compare': ({'path','from_snapshot_id','to_snapshot_id','limit'},{'path','from_snapshot_id','to_snapshot_id'},False,True),
 'code_architecture_preview': ({'path','snapshot_id','limit'},{'path','snapshot_id'},False,True),
 'code_architecture_propose': ({'path','snapshot_id','observation_ids','manual_statements'},{'path','snapshot_id','observation_ids','manual_statements'},True,True),
 'code_task_context': ({'repository','task','limit','max_bytes','detail'},{'repository','task'},False,True),
 'code_link_memory': ({'memory_id','repository','path','line','revision','relation'},{'memory_id','repository','path','line','revision'},True,True), 'code_memory_links': ({'memory_id','limit'},set(),False,True),
 'code_index_repository': ({'path'},{'path'},True,True), 'code_index_status': ({'path'},{'path'},False,True), 'code_search': ({'query','limit'},{'query'},False,True), 'code_symbol': ({'name','limit'},{'name'},False,True), 'code_symbol_search': ({'repository','language','kind','qualified_name_prefix','limit','cursor'},{'repository'},False,True), 'code_references': ({'name','limit'},{'name'},False,True), 'code_graph_walk': ({'name','depth','limit'},{'name'},False,True), 'code_impact': ({'name','limit'},{'name'},False,True), 'code_evidence': ({'name','query','limit','context_lines'},set(),False,True), 'code_review_context': ({'base_revision','limit'},set(),False,True),
 'code_repository_unregister_preview': ({'path'},{'path'},False,True),
 'code_repository_unregister': ({'path','preview_token','confirm'},{'path','preview_token','confirm'},True,True),
 'code_incoming_calls': ({'repository','symbol_id','snapshot','depth','limit','offset','max_bytes'},{'repository','symbol_id'},False,True),
 'code_outgoing_dependencies': ({'repository','symbol_id','snapshot','kinds','depth','limit','offset','max_bytes'},{'repository','symbol_id','kinds'},False,True),
 'prospective_add': ({'content','due','source','session_id','request_id'},{'content'},True,True), 'prospective_list': ({'status','due','overdue','as_of','session_id'},set(),False,True), 'prospective_update': ({'id','status','session_id','request_id'},{'id','status'},True,True), 'evidence_append': ({'content','source','provenance','memory_ids','relation','request_id'},{'content','source'},True,True), 'evidence_list': ({'limit','verify'},set(),False,True), 'evidence_verify': (set(),set(),False,True), 'intent_route': ({'query'},{'query'},False,True), 'retrieval_attribution': ({'query','limit','negative','event','attribution_id','feedback'},{'query'},False,True), 'attribution_feedback': ({'attribution_id','usefulness','factuality','note','request_id'},{'attribution_id'},True,True), 'usefulness_feedback': ({'attribution_id','usefulness','factuality','note','request_id'},{'attribution_id'},True,True), 'context_packet': ({'query','budget','negative'},{'query'},False,True), 'workflow_create': ({'name','steps','request_id'},{'name','steps'},True,True), 'workflow_list': (set(),set(),False,True), 'temporal_normalize': ({'value','now'},{'value'},False,False),
  'freshness_scan': ({'limit','as_of'},set(),False,True), 'provenance_inspect': ({'id'},{'id'},False,True), 'provenance_migrate_imports': ({'limit','confirm','request_id'},{'limit','confirm'},True,True), 'provenance_repair': ({'id','source_ref','source_hash','source_version','user_confirmed','request_id'},{'id'},True,True), 'stale_inspect': ({'id'},{'id'},False,True), 'stale_revalidate': ({'id','source_ref','source_hash','source_version','request_id'},{'id'},True,True), 'stale_revalidation_events': ({'id','limit'},{'id'},False,True), 'conflict_resolve': ({'left','right','winner','authority','confirmed','reason','request_id'},{'left','right','winner','authority','confirmed'},True,True), 'filtered_audit': ({'category','limit'},set(),False,True),
}
_RAW['session_signature_verify'] = ({'document','signature'}, {'document'}, False, True)
_RAW['session_export_select'] = ({'session_id','limit','item_ids','redact_fields','include_pins'}, {'session_id'}, False, True)
_RAW['brain_map'] = ({'query','limit','max_nodes','max_edges','max_bytes','include_bsc','include_activity','anchor_node','neighborhood_nodes','overview_page'}, {'query'}, False, True)
_RAW['code_repository_register'] = ({'alias','path','expected_revision','confirmed','request_id'}, {'alias','path','expected_revision','confirmed','request_id'}, True, True)
_RAW['memory_representations'] = ({'fact_ids'}, {'fact_ids'}, False, True)
_RAW['conflict_resolve'] = ({'left','right','winner','authority','confirmed','reason','request_id','citations','source_hashes'},
                            {'left','right','winner','authority','confirmed','reason','citations','source_hashes','request_id'}, True, True)
_RAW['temporal_normalize'] = ({'value','now','timezone'}, {'value'}, False, False)
_RAW['conflict_history'] = ({'left','right','limit'}, {'left','right'}, False, True)
_RAW['candidate_duplicate_groups'] = ({'limit','scan_limit'}, set(), False, True)
_RAW['candidate_duplicate_dismiss'] = ({'group_id','rules_version','request_id'}, {'group_id','rules_version','request_id'}, True, True)
_RAW['candidate_explain'] = ({'id'}, {'id'}, False, True)
_RAW['correction_request'] = ({'source_turn_id','target_id','confirmed','review_hash','request_id'}, {'source_turn_id'}, True, True)
_RAW['correction_batch'] = ({'source_turn_id','items','confirmed','review_hash','request_id'}, {'source_turn_id','items'}, True, True)
_RAW['capture_consent_inspect'] = (set(), set(), False, True)
_RAW['capture_consent_history'] = ({'limit'}, set(), False, True)
_RAW['capture_consent_set'] = ({'state','denied_categories','retention','existing_history','source','expected_version'}, {'state','denied_categories','retention','existing_history','source','expected_version'}, True, True)
_RAW['forget'] = ({'id','request_id'}, {'id'}, True, True)
_RAW['forget_cleanup_process'] = ({'limit'}, set(), True, True)
_RAW['lifecycle_integrity'] = (set(), set(), False, True)
_RAW['retrieval_attribution'] = (
    {'query','limit','negative','event','attribution_id','feedback',
     'expansion_policy','as_of','prefetch','overlap_start','overlap_end'}, {'query'}, True, True)
_RAW['context_packet'] = (
    {'query','budget','negative','expansion_policy','as_of','prefetch'},
    {'query'}, True, True)
_RAW['retention_preview'] = ({'now','policy_version'}, set(), False, True)
_RAW['retention_receipt'] = ({'request_id'}, {'request_id'}, False, True)
_RAW['retention_execute'] = ({'now','policy_version','preview_hash','confirmed','request_id'}, {'now','policy_version','preview_hash','confirmed','request_id'}, True, True)
_RAW['entity_identity_preview'] = ({'mentions'}, {'mentions'}, False, True)
_RAW['entity_identity_link'] = ({'mentions','canonical_entity_id','review_hash','confirmed','request_id'},
                                {'mentions','canonical_entity_id','review_hash','confirmed','request_id'}, True, True)
_RAW['entity_identity_revoke'] = ({'link_id','reason','confirmed','request_id'},
                                  {'link_id','reason','confirmed','request_id'}, True, True)
from .knowledge import RAW as KNOWLEDGE_RAW
from .knowledge import argument_metadata as knowledge_argument_metadata
_RAW.update(KNOWLEDGE_RAW)
REGISTRY = {name: Operation(name, frozenset(args), frozenset(req), mutating, principal, mutating and name in {'bsc_recover_projections','bsc_rebuild_projections','bsc_purge_expired','bsc_invalidate_projection','bsc_put_sequence','bsc_put_association','remember','correct','prospective_add','prospective_update','evidence_append','attribution_feedback','usefulness_feedback','workflow_create','session_open','candidate_enqueue','candidate_approve','candidate_reject','candidate_retry','candidate_duplicate_dismiss','ingest_turn','embed_current_memories','provenance_repair','provenance_migrate_imports','rehearse','outcome_feedback','stale_revalidate','conflict_resolve','entity_identity_link','entity_identity_revoke'}, 'write' if mutating else 'read') for name,(args,req,mutating,principal) in _RAW.items()}
REGISTRY['retrieval_policy_compare'] = Operation('retrieval_policy_compare', frozenset({'query', 'left_policy', 'right_policy', 'limit', 'candidate_limit', 'work_limit', 'sql_step_limit', 'as_of', 'prefetch'}), frozenset({'query', 'left_policy', 'right_policy'}), permission='diagnostic')
REGISTRY['retrieval_diagnostics'] = Operation('retrieval_diagnostics', frozenset({'scan_limit','prefetch','as_of','query','limit'}), permission='diagnostic')
REGISTRY['freshness_policy_preview'] = Operation('freshness_policy_preview', frozenset({'proposed_policy', 'scan_limit', 'as_of'}), frozenset({'proposed_policy'}), permission='admin')
REGISTRY['freshness_policy_apply'] = Operation('freshness_policy_apply', frozenset({'proposed_policy', 'review_token'}), frozenset({'proposed_policy', 'review_token'}), True, True, False, 'admin')
REGISTRY['retrieval_policy_rollback_preview'] = Operation(
    'retrieval_policy_rollback_preview',
    frozenset({'target_policy', 'query', 'limit', 'candidate_limit', 'work_limit', 'sql_step_limit', 'as_of', 'prefetch'}),
    frozenset({'target_policy', 'query'}), permission='admin')
REGISTRY['retrieval_policy_rollback_apply'] = Operation(
    'retrieval_policy_rollback_apply', frozenset({'expected_policy_revision', 'review_token'}),
    frozenset({'expected_policy_revision', 'review_token'}), True, True, False, 'admin')
REGISTRY['engine_settings_read'] = Operation('engine_settings_read', principal_required=True)
REGISTRY['engine_settings_update'] = Operation('engine_settings_update', frozenset({'expected_version', 'changes'}), frozenset({'expected_version', 'changes'}), True, True, False, 'admin')
REGISTRY['native_tls_inspect'] = Operation('native_tls_inspect', permission='admin', error_audit='none')
REGISTRY['memory_representations'] = Operation(
    'memory_representations', frozenset({'fact_ids'}), frozenset({'fact_ids'}),
    principal_required=True, permission='read', error_audit='none')
REGISTRY['bsc_rebuild'] = Operation('bsc_rebuild', frozenset({'fact_ids'}), frozenset({'fact_ids'}), True, True, True, 'write')
REGISTRY['audit_verify'] = Operation('audit_verify', frozenset({'checkpoint','public_key'}))
REGISTRY['forget'] = Operation('forget', frozenset({'id','request_id'}), frozenset({'id'}), True, True, True, 'write')
REGISTRY['audit_checkpoint'] = Operation('audit_checkpoint', permission='admin')
REGISTRY['retention_execute'] = Operation('retention_execute', frozenset(_RAW['retention_execute'][0]), frozenset(_RAW['retention_execute'][1]), True, True, True, 'write')
REGISTRY['code_repository_register'] = Operation('code_repository_register', frozenset(_RAW['code_repository_register'][0]), frozenset(_RAW['code_repository_register'][1]), True, True, True, 'admin')
from .execution import bind_execution
REGISTRY = bind_execution(REGISTRY)

ALIASES = {'semantic_candidate_enqueue':'candidate_enqueue','semantic_candidate_list':'candidate_list','semantic_candidate_inspect':'candidate_inspect','semantic_candidate_approve':'candidate_approve','semantic_candidate_reject':'candidate_reject','semantic_candidate_retry':'candidate_retry','semantic_candidate_worker_run':'candidate_worker_run','memory_route':'intent_route','evidence_record':'evidence_append','memory_prospective_add':'prospective_add','memory_prospective_list':'prospective_list','memory_prospective_update':'prospective_update','memory_evidence_append':'evidence_append','memory_evidence_list':'evidence_list','memory_intent_route':'intent_route','memory_retrieval_attribution':'retrieval_attribution','memory_context_packet':'context_packet','memory_workflow_create':'workflow_create','memory_workflow_list':'workflow_list','memory_temporal_normalize':'temporal_normalize'}

def resolve(operation):
    if isinstance(operation, str) and operation in RETIRED_OPERATIONS:
        integration, replacements = RETIRED_OPERATIONS[operation]
        raise RetiredOperation(f'{operation} was retired in {RETIRED_IN} with the {integration} integration; use ' + ' or '.join(replacements))
    if not isinstance(operation, str) or operation not in REGISTRY and operation not in ALIASES:
        raise UnknownOperation('unknown operation')
    return ALIASES.get(operation, operation)

def validate(operation, args):
    canonical = resolve(operation)
    if not isinstance(args, dict):
        raise ContractError('args must be an object', code='invalid_args')
    spec = REGISTRY[canonical]
    if canonical == 'search_page' and args.get('expansion_policy') is not None:
        raise UnsupportedArgument('expansion_policy is not supported by search_page; use search or search_hybrid')
    if canonical == 'search_page' and args.get('typo_policy') is not None:
        raise UnsupportedArgument('typo_policy is not supported by search_page; restart with search or search_hybrid')
    if canonical == 'search_page' and args.get('normalization_policy') is not None:
        raise UnsupportedArgument('normalization_policy is not supported by search_page; restart with search or search_hybrid')
    if canonical == 'search_page' and args.get('diversity_policy') is not None:
        raise UnsupportedArgument('diversity_policy is not supported by search_page; use search or search_hybrid')
    if canonical == 'search_page' and args.get('relationship_policy') is not None:
        raise UnsupportedArgument('relationship_policy is not supported by search_page; use search or search_hybrid')
    if canonical == 'search_page' and any(args.get(k) is not None for k in ('overlap_start', 'overlap_end')):
        raise UnsupportedArgument('interval filters are not supported by search_page; use search or search_hybrid without pagination')
    unknown = set(args) - spec.args
    if unknown:
        if canonical in {"ingest_turn", "candidate_propose_batch"}:
            raise UnsupportedArgument("unsupported capture argument")
        raise UnsupportedArgument('unsupported argument: ' + sorted(unknown)[0])
    missing = spec.required - set(args)
    if missing:
        raise MissingArgument('missing argument: ' + sorted(missing)[0])
    return canonical, dict(args), spec

def describe():
    return {'operations': sorted(REGISTRY), 'aliases': dict(ALIASES),
            'retired_operations': {name: {'integration': integration, 'replacement_operations': list(ops), 'retired_in': RETIRED_IN}
                                   for name, (integration, ops) in sorted(RETIRED_OPERATIONS.items())}}


# Argument metadata only: this section does not alter REGISTRY, validation,
# authorization or dispatch. Coverage is the reviewed provider surface, not a
# claim that every administrative operation has a generated schema.
from types import MappingProxyType
from typing import Literal, Tuple, Union


@dataclass(frozen=True)
class Argument:
    """Immutable typed JSON Schema node, retaining reviewed keyword order.

    Nested schemas are Argument nodes; enum/required values and named property
    nodes are tuples. No mutable schema dict is shared with an adapter. Ordered
    constraints preserve the existing standalone artifact byte for byte.
    """
    type: Literal['string', 'integer', 'number', 'boolean', 'array', 'object']
    constraints: Tuple[Tuple[str, 'ArgumentValue'], ...] = ()

    def __post_init__(self):
        if self.type not in {'string', 'integer', 'number', 'boolean', 'array', 'object'}:
            raise ValueError('unsupported argument type')
        if not isinstance(self.constraints, tuple):
            raise TypeError('argument constraints must be immutable tuples')
        seen = set()
        for pair in self.constraints:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise TypeError('argument constraints must contain immutable pairs')
            key, value = pair
            if key in seen:
                raise ValueError('duplicate argument constraint: ' + key)
            seen.add(key)
            if key in {'minimum', 'maximum', 'minItems', 'maxItems'}:
                valid = type(value) in (int, float)
            elif key in {'minLength', 'maxLength'}:
                valid = type(value) is int and value >= 0
            elif key in {'enum', 'required'}:
                valid = isinstance(value, tuple) and all(isinstance(v, str) for v in value)
            elif key == 'properties':
                valid = isinstance(value, tuple) and all(
                    isinstance(pair, tuple) and len(pair) == 2
                    and isinstance(pair[0], str) and isinstance(pair[1], Argument)
                    for pair in value)
            elif key == 'items':
                valid = isinstance(value, Argument)
            elif key == 'additionalProperties':
                valid = isinstance(value, (bool, Argument))
            elif key == 'pattern':
                valid = isinstance(value, str)
            elif key == 'default':
                valid = type(value) in (str, int, float, bool)
            else:
                raise ValueError('unsupported argument constraint: ' + key)
            if not valid:
                raise TypeError('invalid argument constraint: ' + key)

    def to_schema(self):
        result = {'type': self.type}
        for key, value in self.constraints:
            if isinstance(value, Argument):
                value = value.to_schema()
            elif key == 'properties':
                value = {name: node.to_schema() for name, node in value}
            elif key in {'enum', 'required'}:
                value = list(value)
            result[key] = value
        return result


ArgumentValue = Union[str, int, float, bool, Argument, Tuple[str, ...],
                      Tuple[Tuple[str, Argument], ...]]

_STRING = Argument('string')
_SUBJECT_ID = _STRING
_BOOLEAN = Argument('boolean')
_STRINGS = Argument('array', (('items', _STRING),))
_NONNEGATIVE = Argument('integer', (('minimum', 0),))
_LIMIT_20 = Argument('integer', (('minimum', 1), ('maximum', 20)))
_LIMIT_100 = Argument('integer', (('minimum', 1), ('maximum', 100)))
_LIMIT_200 = Argument('integer', (('minimum', 1), ('maximum', 200)))
_LIMIT_500 = Argument('integer', (('minimum', 1), ('maximum', 500)))
_LIMIT_1000 = Argument('integer', (('minimum', 1), ('maximum', 1000)))
_UNIT_INTERVAL = Argument('number', (('minimum', 0), ('maximum', 1)))
_PREFETCH = Argument('boolean', (('default', False),))
_DOCUMENT = Argument('string', (('enum', ('MEMORY.md', 'USER.md')),))

_COMPARISON_POLICY = Argument('object', (
    ('additionalProperties', False), ('required', ('version',)),
    ('properties', (
        ('version', Argument('string', (('enum', ('lexical-v1', 'result-diversity-v1', 'result-diversity-v2', 'result-diversity-v3', 'result-diversity-v4')),))),
        ('relevance_floor', Argument('number', (('minimum', 0.5), ('maximum', 1)))),
    )),
))
_RETRIEVAL_POLICY_SELECTION = Argument('object', (
    ('additionalProperties', False),
    ('properties', (
        ('version', Argument('string', (('enum', ('native-default-v1', 'result-diversity-v1', 'result-diversity-v2', 'result-diversity-v3', 'result-diversity-v4')),))),
        ('relevance_floor', Argument('number', (('minimum', 0.5), ('maximum', 1))),),
    )),
))
_FRESHNESS_SELECTOR = Argument('string', (('minLength', 1), ('maxLength', 128)))
_FRESHNESS_POLICY = Argument('object', (
    ('additionalProperties', False), ('required', ('version', 'rules')),
    ('properties', (
        ('version', _FRESHNESS_SELECTOR),
        ('rules', Argument('array', (('maxItems', 100), ('items', Argument('object', (
            ('additionalProperties', False), ('properties', (
                ('category', _FRESHNESS_SELECTOR), ('source_type', _FRESHNESS_SELECTOR),
                ('review_after_days', Argument('number', (('minimum', 0),))),
                ('suppress_after_days', Argument('number', (('minimum', 0),))),
            )),
        )))))),
    )),
))

_RELATIONSHIP_POLICY = Argument('object', (
    ('additionalProperties', False),
    ('properties', (
        ('version', Argument('string', (('enum', ('relationship-v1', 'relationship-interval-v1')),
                                        ('default', 'relationship-v1')))),
        ('max_hops', Argument('integer', (('minimum', 0), ('maximum', 3), ('default', 2)))),
        ('max_results', Argument('integer', (('minimum', 1), ('maximum', 64), ('default', 32)))),
        ('max_expansions', Argument('integer', (('minimum', 1), ('maximum', 128), ('default', 128)))),
        ('max_work', Argument('integer', (('minimum', 1), ('maximum', 4096), ('default', 2048)))),
        ('max_sql_steps', Argument('integer', (('minimum', 1), ('maximum', 200000), ('default', 200000)))),
    )),
))
_FALLBACK_BOUNDS = (
    ('candidate_limit', Argument('integer', (('minimum', 1), ('maximum', 64)))),
    ('max_work', Argument('integer', (('minimum', 1), ('maximum', 2000000)))),
    ('max_sql_steps', Argument('integer', (('minimum', 1), ('maximum', 200000)))),
)
_TYPO_POLICY = Argument('object', (
    ('additionalProperties', False),
    ('properties', (
        ('version', Argument('string', (('enum', ('typo-fallback-v1',)),))),
        ('terms', Argument('array', (('minItems', 1), ('maxItems', 1),
                                   ('items', Argument('string', (('pattern', '^[a-z]{5,24}$'),)))))),
    ) + _FALLBACK_BOUNDS),
    ('required', ('terms',)),
))
_EXPANSION_POLICY = Argument('object', (
    ('additionalProperties', False),
    ('properties', (
        ('version', Argument('string', (('enum', ('query-expansion-v1', 'query-expansion-v2', 'git-working-tree-v1')),))),
        ('aliases', Argument('array', (('minItems', 1), ('maxItems', 1),
                                     ('items', Argument('string', (('enum', ('postgres-engine', 'workflow-next-action', 'git-working-tree')),)))))),
    ) + _FALLBACK_BOUNDS),
    ('required', ('version', 'aliases')),
))
# Diversity policy: opt-in bounded evidence diversity for search and search_hybrid.
# Exposed on MCP search/search_hybrid; default v2 unchanged, v3/v4 explicit opt-in.
_DIVERSITY_POLICY = Argument('object', (
    ('additionalProperties', False),
    ('properties', (
        ('version', Argument('string', (('enum', ('result-diversity-v1', 'result-diversity-v2', 'result-diversity-v3', 'result-diversity-v4')),))),
        ('candidate_limit', Argument('integer', (('minimum', 1), ('maximum', 256), ('default', 256)))),
        ('relevance_floor', Argument('number', (('minimum', 0.5), ('maximum', 1), ('default', 0.5)))),
    )),
))
# Normalization policy: opt-in multilingual spelling normalization for search and search_hybrid.
# Exposed on MCP search/search_hybrid; terms/language required, version defaults to v1.
_NORMALIZATION_POLICY = Argument('object', (
    ('additionalProperties', False),
    ('properties', (
        ('version', Argument('string', (('enum', ('multilingual-normalization-v1', 'multilingual-normalization-v2')),))),
        ('language', _STRING),
        ('terms', Argument('array', (('minItems', 1), ('maxItems', 3),
                                    ('items', _STRING)))),
    )),
    ('required', ('language', 'terms')),
))
_ENTITY_MENTION = Argument('object', (
    ('additionalProperties', False),
    ('properties', (
        ('memory_id', Argument('string', (('minLength', 1), ('maxLength', 256)))),
        ('entity_name', Argument('string', (('minLength', 1), ('maxLength', 256)))),
    )),
    ('required', ('memory_id', 'entity_name')),
))
_ENTITY_MENTIONS = Argument('array', (('minItems', 2), ('maxItems', 16), ('items', _ENTITY_MENTION)))


def _strings(*names):
    return dict.fromkeys(names, _STRING)


# These are canonical operation/argument names, never provider tool names.
# Bounds specific to an operation remain specific (e.g. page vs hybrid limits).
ARGUMENT_METADATA = MappingProxyType({name: MappingProxyType(fields) for name, fields in {
    **knowledge_argument_metadata(Argument),
    'session_signature_verify': {'document': Argument('object'), 'signature': Argument('object')},
    'session_export_select': {
        'session_id': Argument('string', (('minLength', 1), ('maxLength', 100))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 1000))),
        'item_ids': Argument('array', (('maxItems', 1000),
                                     ('items', Argument('string', (('minLength', 1), ('maxLength', 128)))))),
        'redact_fields': Argument('array', (('maxItems', 3),
                                          ('items', Argument('string', (('enum', ('content', 'source', 'pinned')),))))),
        'include_pins': Argument('boolean')},
    'bsc_sequence_recall': {
        'from_position': Argument('integer', (('minimum', 0), ('maximum', 255))),
        'episode': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 32))),
        'prefetch': Argument('boolean')},
    'bsc_association_recall': {
        'subject': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'relation': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 32))),
        'prefetch': Argument('boolean')},
    'bsc_rebuild': {'fact_ids': Argument('array', (('minItems', 1), ('maxItems', 200), ('items', Argument('string', (('minLength', 1), ('maxLength', 128))))))},
    'bsc_put_association': {
        'subject': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'relation': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'value': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'role': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'memory_id': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'dimensions': Argument('integer', (('minimum', 256), ('maximum', 65536))),
        'expires_at': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'request_id': Argument('string', (('minLength', 1), ('maxLength', 128)))},
    'bsc_query_association': {
        'subject': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'relation': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'candidates': Argument('array', (('minItems', 1), ('maxItems', 256), ('items', Argument('string', (('minLength', 1), ('maxLength', 4096)))))),
        'role': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'dimensions': Argument('integer', (('minimum', 256), ('maximum', 65536)))},
    'bsc_put_sequence': {
        'items': Argument('array', (('minItems', 1), ('maxItems', 256), ('items', Argument('string', (('minLength', 1), ('maxLength', 4096)))))),
        'memory_id': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'dimensions': Argument('integer', (('minimum', 256), ('maximum', 65536))),
        'expires_at': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'request_id': Argument('string', (('minLength', 1), ('maxLength', 128)))},
    'bsc_query_sequence': {
        'sequence': Argument('array', (('minItems', 1), ('maxItems', 256), ('items', Argument('string', (('minLength', 1), ('maxLength', 4096)))))),
        'dimensions': Argument('integer', (('minimum', 256), ('maximum', 65536)))},
    'bsc_invalidate_projection': {
        'projection_id': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'memory_id': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'document_name': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'request_id': Argument('string', (('minLength', 1), ('maxLength', 128)))},
    'bsc_rebuild_projections': {
        'scope': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'request_id': Argument('string', (('minLength', 1), ('maxLength', 128)))},
    'bsc_purge_expired': {
        'request_id': Argument('string', (('minLength', 1), ('maxLength', 128)))},
    'bsc_recover_projections': {
        'projection_id': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'memory_id': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'request_id': Argument('string', (('minLength', 1), ('maxLength', 128)))},
'brain_map': {
        'overview_page': Argument('integer', (('minimum', 1), ('maximum', 100000))),
        'anchor_node': Argument('string', (('pattern', r'^(?:memory|entity|citation|experimental_bsc):[0-9a-f]{64}$'),)),
        'neighborhood_nodes': Argument('integer', (('minimum', 1), ('maximum', 120))),
        'include_bsc': Argument('boolean'),
        'include_activity': Argument('boolean'),
        'query': Argument('string', (('minLength', 0), ('maxLength', 8192))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 20))),
        'max_nodes': Argument('integer', (('minimum', 2), ('maximum', 200))),
        'max_edges': Argument('integer', (('minimum', 1), ('maximum', 400))),
        'max_bytes': Argument('integer', (('minimum', 1800), ('maximum', 50000)))},
    'memory_representations': {
        'fact_ids': Argument('array', (('minItems', 1), ('maxItems', 32), ('items', Argument('string', (('minLength', 1), ('maxLength', 128))))))},
    'retrieval_policy_compare': {
        'query': Argument('string', (('minLength', 1), ('maxLength', 2048))),
        'left_policy': _COMPARISON_POLICY, 'right_policy': _COMPARISON_POLICY,
        'limit': Argument('integer', (('minimum', 1), ('maximum', 20))),
        'candidate_limit': Argument('integer', (('minimum', 1), ('maximum', 256))),
        'work_limit': Argument('integer', (('minimum', 1), ('maximum', 32768))),
        'sql_step_limit': Argument('integer', (('minimum', 100), ('maximum', 200000))),
        'as_of': _STRING, 'prefetch': _BOOLEAN},
    'freshness_policy_preview': {'proposed_policy': _FRESHNESS_POLICY,
                                 'scan_limit': _LIMIT_1000, 'as_of': _STRING},
    'freshness_policy_apply': {'proposed_policy': _FRESHNESS_POLICY,
                              'review_token': Argument('string', (('minLength', 1), ('maxLength', 8192)))},
    'retrieval_policy_rollback_preview': {
        'target_policy': _RETRIEVAL_POLICY_SELECTION,
        'query': Argument('string', (('minLength', 1), ('maxLength', 2048))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 20))),
        'candidate_limit': Argument('integer', (('minimum', 1), ('maximum', 256))),
        'work_limit': Argument('integer', (('minimum', 1), ('maximum', 32768))),
        'sql_step_limit': Argument('integer', (('minimum', 100), ('maximum', 200000))),
        'as_of': _STRING, 'prefetch': _BOOLEAN},
    'retrieval_policy_rollback_apply': {
        'expected_policy_revision': Argument('string', (('minLength', 1), ('maxLength', 128))),
        'review_token': Argument('string', (('minLength', 1), ('maxLength', 16384)))},
    'engine_settings_read': {},
    'engine_settings_update': {
        'expected_version': _STRING,
        'changes': Argument('object', (('additionalProperties', False), ('properties', (
            ('embedding_timeout', Argument('number', (('minimum', 0.1), ('maximum', 60)))),
            ('embedding_recovery_timeout', Argument('number', (('minimum', 1), ('maximum', 300)))),
        ))))},
    'candidate_explain': _strings('id'),
    'candidate_duplicate_groups': {'limit': _LIMIT_100, 'scan_limit': _LIMIT_500},
    'candidate_duplicate_dismiss': {'group_id': _STRING, 'rules_version': _STRING, 'request_id': _STRING},
    'capture_consent_inspect': {},
    'capture_consent_history': {'limit': _LIMIT_500},
    'capture_consent_set': {
        'state': Argument('string', (('enum', ('active', 'paused', 'revoked')),)),
        'denied_categories': _STRINGS,
        'retention': Argument('string', (('enum', ('durable', 'no_capture')),)),
        'existing_history': Argument('string', (('enum', ('retain', 'separate_erasure')),)),
        'source': _STRING, 'expected_version': _NONNEGATIVE},
    'retrieval_diagnostics': {
        'scan_limit': Argument('integer', (('minimum', 1), ('maximum', 1000), ('default', 200))),
        'query': Argument('string', (('minLength', 1), ('maxLength', 8192))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 1000), ('default', 5))),
        'prefetch': _PREFETCH, 'as_of': _STRING},
    'lifecycle_integrity': {},
    'provenance_inspect': _strings('id'),
    'provenance_repair': {**_strings('id', 'source_ref', 'source_hash', 'source_version', 'request_id'),
                          'user_confirmed': _BOOLEAN},
    'conflict_explain': _strings('left', 'right'),
    'conflict_history': {**_strings('left', 'right'), 'limit': _LIMIT_500},
    'conflict_resolve': {
        **_strings('left', 'right', 'winner', 'authority', 'reason', 'request_id'),
        'confirmed': _BOOLEAN,
        'citations': Argument('array', (('items', _STRING), ('minItems', 1))),
        'source_hashes': Argument('object', (('additionalProperties', _STRING),))},
    'ingest_turn': {
        **_strings('conversation_id', 'session_id', 'turn_id', 'content', 'observed_at',
                   'extractor_version', 'request_id'),
        'retention': Argument('string', (('enum', ('durable',)),))},
    'search': {**_strings('query', 'as_of', 'overlap_start', 'overlap_end', 'subject_id'),
              'subject_id': _SUBJECT_ID,
              'limit': _LIMIT_1000, 'prefetch': _BOOLEAN, 'resolve': _BOOLEAN,
              'relationship_policy': _RELATIONSHIP_POLICY,
              'diversity_policy': _DIVERSITY_POLICY, 'normalization_policy': _NORMALIZATION_POLICY,
              'typo_policy': _TYPO_POLICY, 'expansion_policy': _EXPANSION_POLICY},
    'search_page': {**_strings('query', 'cursor', 'as_of'), 'limit': _LIMIT_100,
                    'prefetch': _BOOLEAN, 'resolve': _BOOLEAN},
    'search_hybrid': {**_strings('query', 'as_of', 'overlap_start', 'overlap_end', 'subject_id'),
                      'subject_id': _SUBJECT_ID,
                      'limit': _LIMIT_20, 'prefetch': _BOOLEAN,
                      'relationship_policy': _RELATIONSHIP_POLICY,
                      'diversity_policy': _DIVERSITY_POLICY, 'normalization_policy': _NORMALIZATION_POLICY,
                      'typo_policy': _TYPO_POLICY, 'expansion_policy': _EXPANSION_POLICY},
    'entity_identity_preview': {'mentions': _ENTITY_MENTIONS},
    'entity_identity_link': {
        'mentions': _ENTITY_MENTIONS,
        'canonical_entity_id': Argument('string', (('minLength', 36), ('maxLength', 36))),
        'review_hash': Argument('string', (('minLength', 64), ('maxLength', 64))),
        'confirmed': _BOOLEAN,
        'request_id': Argument('string', (('minLength', 16), ('maxLength', 128)))},
    'entity_identity_revoke': {
        'link_id': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'reason': Argument('string', (('minLength', 1), ('maxLength', 1024))),
        'confirmed': _BOOLEAN,
        'request_id': Argument('string', (('minLength', 16), ('maxLength', 128)))},
    'temporal_normalize': _strings('value', 'now', 'timezone'),
    'retrieval_attribution': {
        **_strings('query', 'as_of', 'overlap_start', 'overlap_end'), 'limit': _LIMIT_20, 'negative': _STRINGS,
        'event': Argument('string', (('enum', ('supplied', 'used', 'cited', 'contradicted')),)),
        'prefetch': _PREFETCH, 'expansion_policy': _EXPANSION_POLICY},
    'usefulness_feedback': {**_strings('attribution_id', 'note', 'request_id'),
                            'usefulness': _UNIT_INTERVAL, 'factuality': _UNIT_INTERVAL},
    'working_memory_add': {
        **_strings('session_id', 'content'),
        'source': Argument('string', (('default', 'session'),)),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 1000), ('default', 20)))},
    'working_memory_get': {
        **_strings('session_id'),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 1000), ('default', 20)))},
    'working_memory_clear': _strings('session_id'),
    'remember': _strings('content', 'source', 'category'),
    'forget': _strings('id', 'request_id'),
    'forget_cleanup_process': {'limit': _LIMIT_1000},
    'retention_preview': _strings('now', 'policy_version'),
    'retention_execute': {**_strings('now', 'policy_version', 'preview_hash', 'request_id'),
                          'confirmed': _BOOLEAN},
    'retention_receipt': _strings('request_id'),
    'correct': _strings('id', 'content', 'source', 't_valid', 'request_id'),
    'correction_history': {**_strings('id'), 'limit': _LIMIT_500},
    'correction_request': {**_strings('source_turn_id', 'target_id', 'review_hash', 'request_id'),
                           'confirmed': _BOOLEAN},
    'correction_batch': {
        **_strings('source_turn_id', 'review_hash', 'request_id'),
        'confirmed': _BOOLEAN,
        'items': Argument('array', (
            ('minItems', 2), ('maxItems', 20),
            ('items', Argument('object', (
                ('additionalProperties', False),
                ('properties', (
                    ('target_id', Argument('string', (('minLength', 1), ('maxLength', 512)))),
                    ('replacement', Argument('string', (('minLength', 1), ('maxLength', 4096)))),
                    ('replacement_sha256', Argument('string', (('pattern', '^[0-9a-f]{64}$'),)),),
                )),
                ('required', ('target_id', 'replacement', 'replacement_sha256')),
            ))),
        )),
    },
    'inspect': _strings('id'),
    'rehearse': _strings('fact_id', 'source'),
    'belief_audit': _strings('fact_id'),
    'consolidate': {'fact_ids': _STRINGS, 'source': _STRING},
    'set_uncertainty': {**_strings('fact_id', 'reason'), 'confidence': _UNIT_INTERVAL},
    'reconsolidate': {'episode_id': _STRING, 'positive': _BOOLEAN},
    'graph_walk': {'fact_id': _STRING, 'depth': Argument('integer')},
    'enqueue_clarification': {'question': _STRING, 'fact_ids': _STRINGS},
    'embedding_search': {**_strings('query', 'as_of'), 'limit': _LIMIT_1000},
    'redact': _strings('text'),
    'set_retention': _strings('fact_id', 'expires_at', 'policy'),
    'code_repository_register': {
        'alias': Argument('string', (('minLength', 1), ('maxLength', 64), ('pattern', r'^[A-Za-z0-9][A-Za-z0-9._-]*$'))),
        'path': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'expected_revision': Argument('string', (('pattern', r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$'),)),
        'confirmed': _BOOLEAN,
        'request_id': Argument('string', (('minLength', 16), ('maxLength', 128), ('pattern', r'^[A-Za-z0-9-]+$')))},
    'code_project_overview': {
        'repository': Argument('string', (('minLength', 1),)),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 30), ('default', 10))),
        'max_bytes': Argument('integer', (('minimum', 1500), ('maximum', 50000), ('default', 6000)))},
    'code_scope_preview': {'path': Argument('string', (('minLength', 1), ('maxLength', 4096)))},
    'code_revision_snapshots': {
        'path': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 10), ('default', 10)))},
    'code_revision_compare': {
        'path': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'from_snapshot_id': Argument('string', (('minLength', 1), ('maxLength', 80))),
        'to_snapshot_id': Argument('string', (('minLength', 1), ('maxLength', 80))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 100), ('default', 100)))},
    'code_architecture_preview': {
        'path': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'snapshot_id': Argument('string', (('minLength', 1), ('maxLength', 80))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 20), ('default', 20)))},
    'code_architecture_propose': {
        'path': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'snapshot_id': Argument('string', (('minLength', 1), ('maxLength', 80))),
        'observation_ids': Argument('array', (
            ('minItems', 1), ('maxItems', 10),
            ('items', Argument('string', (('minLength', 1), ('maxLength', 64)))),
        )),
        'manual_statements': Argument('array', (
            ('minItems', 1), ('maxItems', 10),
            ('items', Argument('string', (('minLength', 1), ('maxLength', 1000)))),
        ))},
    'code_repository_unregister_preview': {'path': Argument('string', (('minLength', 1), ('maxLength', 4096)))},
    'code_repository_unregister': {
        'path': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'preview_token': Argument('string', (('minLength', 40), ('maxLength', 128))),
        'confirm': _BOOLEAN},
    'code_untracked_preview': {
        'repository': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'offset': Argument('integer', (('minimum', 0), ('maximum', 100000), ('default', 0))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 100), ('default', 100))),
        'preview_token': Argument('string', (('minLength', 40), ('maxLength', 128)))},
    'code_untracked_index': {
        'repository': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'untracked_paths': Argument(
            'array',
            (('minItems', 1), ('maxItems', 100), ('items', Argument('string', (('minLength', 1), ('maxLength', 4096))))),
        ),
        'preview_token': Argument('string', (('minLength', 40), ('maxLength', 128)))},
    'code_symbol_search': {
        'repository': Argument('string', (('minLength', 1), ('maxLength', 4096))),
        'language': Argument('string', (('minLength', 1), ('maxLength', 64))),
        'kind': Argument('string', (('minLength', 1), ('maxLength', 64))),
        'qualified_name_prefix': Argument('string', (('minLength', 1), ('maxLength', 256))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 100), ('default', 20))),
        'cursor': Argument('string', (('minLength', 1), ('maxLength', 4096)))},
    'code_incoming_calls': {
        'repository': Argument('string', (('minLength', 1),)),
        'symbol_id': Argument('integer', (('minimum', 1),)),
        'snapshot': Argument('string', (('minLength', 1), ('maxLength', 300))),
        'depth': Argument('integer', (('minimum', 1), ('maximum', 5), ('default', 2))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 30), ('default', 20))),
        'offset': Argument('integer', (('minimum', 0), ('maximum', 500), ('default', 0))),
        'max_bytes': Argument('integer', (('minimum', 2000), ('maximum', 30000), ('default', 12000)))},
    'code_outgoing_dependencies': {
        'repository': Argument('string', (('minLength', 1),)),
        'symbol_id': Argument('integer', (('minimum', 1),)),
        'snapshot': Argument('string', (('minLength', 1), ('maxLength', 300))),
        'kinds': Argument(
            'array',
            (('minItems', 1), ('maxItems', 3),
             ('items', Argument('string', (('enum', ('call', 'import', 'reference')),)))),
        ),
        'depth': Argument('integer', (('minimum', 1), ('maximum', 5), ('default', 2))),
        'limit': Argument('integer', (('minimum', 1), ('maximum', 30), ('default', 20))),
        'offset': Argument('integer', (('minimum', 0), ('maximum', 500), ('default', 0))),
        'max_bytes': Argument('integer', (('minimum', 2000), ('maximum', 30000), ('default', 12000)))},
    'search_capabilities': {},
    'health': {},
    'conflict_review': {'limit': _LIMIT_200},
    'document': {'name': _DOCUMENT},
    'doc_sync': {**_strings('content_b64', 'sha256'), 'name': _DOCUMENT,
                 'expected_revision': _NONNEGATIVE},
    'context_packet': {
        **_strings('query', 'as_of'),
        'budget': Argument('integer', (('minimum', 1), ('default', 2000))),
        'negative': _STRINGS, 'prefetch': _PREFETCH, 'expansion_policy': _EXPANSION_POLICY},
}.items()})

# Refusal fields describe rejected requests, not accepted contract arguments.
# Keeping them separate prevents metadata from widening the actual operation.
REFUSAL_ARGUMENT_METADATA = MappingProxyType({name: MappingProxyType(fields) for name, fields in {
    'search_page': {'overlap_start': _STRING, 'overlap_end': _STRING,
                    'relationship_policy': _RELATIONSHIP_POLICY,
                    'typo_policy': _TYPO_POLICY, 'expansion_policy': _EXPANSION_POLICY},
    'embedding_search': {'relationship_policy': _RELATIONSHIP_POLICY,
                         'typo_policy': _TYPO_POLICY, 'expansion_policy': _EXPANSION_POLICY},
    'context_packet': {'typo_policy': _TYPO_POLICY},
}.items()})


def argument_schema(operation, name, *, refused=False, metadata=None):
    """Return a fresh schema; absent metadata fails closed, never guesses a type."""
    if refused:
        metadata = REFUSAL_ARGUMENT_METADATA
    elif metadata is None:
        metadata = ARGUMENT_METADATA
    try:
        node = metadata[operation][name]
    except KeyError:
        raise ValueError(f'missing argument metadata for {operation}.{name}') from None
    return node.to_schema()
