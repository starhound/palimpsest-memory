"""Native, read-only conflict explanation over scoped OpenSearch authority."""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from typing import Annotated

from mcp.types import ToolAnnotations
from pydantic import Field, StrictInt

from palimpsest.opensearch_authority import _now


def _source_evidence(row):
    evidence = {key: row.get(key) for key in (
        'source', 'provenance_ref', 'provenance_hash', 'provenance_version',
        'provenance_status', 'stale_status', 'stale_source_hash', 'stale_source_version')}
    evidence['source_ref'] = evidence.get('provenance_ref') or row.get('source')
    evidence['content_hash'] = hashlib.sha256(row['content'].encode()).hexdigest()
    evidence['evidence_hash'] = hashlib.sha256(json.dumps(
        evidence, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return evidence


def explain(authority, left, right):
    if not isinstance(left, str) or not left.strip() or not isinstance(right, str) or not right.strip():
        raise ValueError('two memory IDs are required')
    if left == right:
        raise ValueError('conflict claims must be distinct')
    # Each inspect is scope-pinned and realtime; no search hit or timestamp is
    # treated as conflict evidence or an authority ordering.
    a, b = authority.inspect(left), authority.inspect(right)
    evidence = {left: _source_evidence(a), right: _source_evidence(b)}
    aw, bw = set(re.findall(r'\w+', a['content'].lower())), set(re.findall(r'\w+', b['content'].lower()))
    same = evidence[left]['source_ref'] == evidence[right]['source_ref']
    return {
        'contract_version': 'authority-conflict-v1', 'decision': 'abstain', 'status': 'unresolved',
        'left': {'id': left, 'content': a['content'], 'conflict_status': None},
        'right': {'id': right, 'content': b['content'], 'conflict_status': None},
        'comparison': {'shared_terms': sorted(aw & bw)[:50],
                       'left_only': sorted(aw - bw)[:50], 'right_only': sorted(bw - aw)[:50]},
        'authority_comparison': 'same_source_reference' if same else 'distinct_sources_no_rank_policy',
        'source_evidence': evidence, 'automatic_selection': False,
        'recommended_action': 'conflict_review',
    }


def review(authority, limit):
    """Nominate similar current claims; never record or resolve a conflict."""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('limit must be between 1 and 200')
    authority.verify()
    ranked = authority._hits({'bool': {'filter': authority._active_filters(),
                                      'must_not': [{'term': {'source': 'canary'}}]}},
                             150, sort=[{'updated_at': 'desc'}, {'_doc': 'asc'}])
    ids = list(ranked)
    docs = [doc for start in range(0, len(ids), 24) for doc in authority._recall_docs(ids[start:start + 24])]
    observed = _now()
    facts, entities, words = {}, {}, {}
    buckets = defaultdict(list)
    for ident, doc in zip(ids, docs, strict=True):
        if (not authority._current_hybrid_eligible(doc, ident, prefetch=False, observed=observed)
                or ranked[ident][1:] != (doc['_seq_no'], doc['_primary_term'])):
            continue
        row = doc['_source']
        facts[ident] = row['content']
        entities[ident] = {entity.lower() for entity in row['entity_keys']}
        words[ident] = set(re.findall(r'\w+', row['content'].lower()))
        for entity in sorted(entities[ident]):
            if len(buckets[entity]) < 30:
                buckets[entity].append(ident)
    results, seen = [], set()
    for candidates in buckets.values():
        for i, a in enumerate(candidates):
            for b in candidates[i + 1:]:
                left, right = sorted((a, b))
                if (left, right) in seen or facts[left] == facts[right]:
                    continue
                seen.add((left, right))
                similarity = len(words[left] & words[right]) / max(1, len(words[left] | words[right]))
                if similarity >= 0.18:
                    results.append({'left': left, 'right': right,
                        'shared_entities': sorted(entities[left] & entities[right]),
                        'similarity': round(similarity, 4),
                        'left_content': facts[left], 'right_content': facts[right]})
    results.sort(key=lambda row: (-len(row['shared_entities']), -row['similarity'], row['left'], row['right']))
    authority.verify()
    return results[:limit]


def register_conflict_tools(server, authority, *, invoke):
    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_conflict_explain(left: str, right: str) -> dict:
        """Compare two exact scoped claims without ranking or selecting a winner."""
        return await invoke(lambda: explain(authority, left, right), operation='conflict_explain')

    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_conflict_review(limit: Annotated[StrictInt, Field(ge=1, le=200)] = 50) -> list[dict]:
        """Nominate similar current claims for review without choosing a winner."""
        return await invoke(review, authority, limit, operation='conflict_review')