"""Content-free reason traces for evidence already returned by retrieval."""
import json

VERSION = 'retrieval-reason-trace-v1'
MAX_BYTES = 65536
_VERSIONS = {
    'query-support-v1', 'query-support-v2', 'query-support-v3', 'support-v1', 'bsc-literal-support-v1',
    'query-expansion-v1', 'query-expansion-v2', 'typo-fallback-v1',
    'multilingual-normalization-v1', 'multilingual-normalization-v2',
    'relationship-v1', 'relationship-interval-v1',
    'result-diversity-v1', 'result-diversity-v2', 'result-diversity-v3',
    'result-diversity-v4',
}
_METHODS = {'exact', 'bounded-typo-fallback', 'bounded-query-expansion'}


def _known_version(value):
    return value if isinstance(value, str) and value in _VERSIONS else 'unknown'


def _trace(row, rank):
    support_version = row.get('query_support_version') or row.get('threshold_version')
    if row.get('relationship_chain'):
        support_reason = 'bounded_lexical_chain_supported'
    elif row.get('query_supported_clauses') is not None:
        support_reason = 'query_clauses_supported'
    elif row.get('lexical_match_score') is not None:
        support_reason = 'lexical_match_supported'
    else:
        support_reason = 'support_reason_unknown'

    transformations = []
    expansion = row.get('expansion_retrieval')
    if isinstance(expansion, dict):
        method = expansion.get('method')
        transformations.append({
            'kind': 'reviewed_lexical_expansion',
            'policy_version': _known_version(expansion.get('version')),
            'method': method if isinstance(method, str) and method in _METHODS else 'unknown',
            'fallback_attempted': expansion.get('fallback_attempted')
            if type(expansion.get('fallback_attempted')) is bool else None,
        })
    normalization = row.get('normalization')
    if isinstance(normalization, dict):
        exact_support = normalization.get('exact_support')
        transformations.append({
            'kind': 'normalization',
            'policy_version': _known_version(normalization.get('version')),
            'exact_support': exact_support if type(exact_support) is bool else None,
        })
    typo = row.get('typo_retrieval')
    if isinstance(typo, dict):
        method = typo.get('method')
        transformations.append({
            'kind': 'bounded_typo_fallback',
            'policy_version': _known_version(typo.get('version')),
            'method': method if isinstance(method, str) and method in _METHODS else 'unknown',
            'fallback_attempted': typo.get('fallback_attempted')
            if type(typo.get('fallback_attempted')) is bool else None,
        })
    relationship = row.get('relationship_chain')
    if isinstance(relationship, dict):
        transformations.append({
            'kind': 'relationship_chain',
            'policy_version': _known_version(relationship.get('policy_version')),
            'evidence_policy': 'lexical_chain_not_entailment',
        })

    path = row.get('retrieval_path')
    path = path if path in {'direct', 'entity-neighbor'} else 'unknown'
    presentation = {'rank': rank, 'path': path,
                    'source_independence': 'unknown'}
    diversity = row.get('diversity')
    if isinstance(diversity, dict):
        count = diversity.get('same_source_results')
        presentation['diversity'] = {
            'policy_version': _known_version(diversity.get('version')),
            'same_source_result_count': count if type(count) is int and count >= 0 else None,
            'source_label_is_authority': False,
        }

    return {
        'version': VERSION,
        'returned_evidence': {'decision': 'returned', 'reason_code': 'passed_current_retrieval_gates'},
        'support': {
            'decision': 'supported', 'policy_version': _known_version(support_version),
            'reason_code': support_reason,
            'support_reason_unknown': support_reason == 'support_reason_unknown',
        },
        'transformations': transformations,
        'presentation': presentation,
    }


def attach(results):
    """Annotate returned rows only, with one aggregate serialized-byte cap."""
    if not results:
        return None
    used = 2  # trace-object array brackets
    traced = 0
    for rank, row in enumerate(results, start=1):
        if not isinstance(row, dict):
            continue
        trace = _trace(row, rank)
        encoded = json.dumps(trace, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        needed = len(encoded) + (1 if traced else 0)
        if used + needed > MAX_BYTES:
            continue
        row['retrieval_reason_trace'] = trace
        used += needed
        traced += 1
    return {'version': VERSION, 'traced_result_count': traced,
            'untraced_result_count': max(0, len(results) - traced),
            'serialized_trace_bytes': used, 'max_serialized_trace_bytes': MAX_BYTES,
            'truncated': traced < len(results)}
