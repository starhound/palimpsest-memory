"""Native conflict explanation, bounded review and reviewed resolution."""
from __future__ import annotations

import re
from collections import defaultdict
from functools import partial
from typing import Annotated

from mcp.types import ToolAnnotations
from pydantic import Field, StrictInt

from palimpsest.opensearch_authority import _now
from palimpsest.opensearch_conflict_resolution import (
    OpenSearchConflictResolution,
    source_evidence,
)

__all__ = ['explain', 'history', 'review', 'register_conflict_tools', 'source_evidence']


def explain(authority, left, right):
    return OpenSearchConflictResolution(authority).explain(left, right)


def history(authority, left, right, limit=50):
    return OpenSearchConflictResolution(authority).history(left, right, limit)


def review(authority, limit):
    """Nominate similar current claims; never record or resolve a conflict."""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('limit must be between 1 and 200')
    authority.verify()
    ranked = authority._hits({'bool': {'filter': authority._active_filters(),
                                      'must_not': [{'term': {'source': 'canary'}},
                                                   {'terms': {'conflict_status': ['resolved_alternative']}}]}},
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


def register_conflict_tools(server, authority, *, invoke, resolutions=True):
    service = OpenSearchConflictResolution(authority)

    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_conflict_explain(left: str, right: str) -> dict:
        """Compare two exact scoped claims and report any recorded decision."""
        return await invoke(lambda: service.explain(left, right), operation='conflict_explain')

    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_conflict_review(limit: Annotated[StrictInt, Field(ge=1, le=200)] = 50) -> list[dict]:
        """Nominate similar current claims for review without choosing a winner."""
        return await invoke(review, authority, limit, operation='conflict_review')

    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_conflict_history(left: str, right: str,
                                      limit: Annotated[StrictInt, Field(ge=1, le=500)] = 50) -> dict:
        """Read scoped conflict decision events for the claim pair in recorded order."""
        return await invoke(partial(service.history, left, right), limit,
                            operation='conflict_history')

    if resolutions:
        # A v1 index has no conflict fields, so do not advertise a write that
        # cannot be persisted.
        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': False}))
        async def memory_conflict_resolve(left: str, right: str, winner: str, authority: str,
                                          confirmed: bool, reason: str,
                                          citations: Annotated[list[str], Field(min_length=1)],
                                          source_hashes: dict[str, str], request_id: str) -> dict:
            """Record one reviewed decision; the losing claim is withheld from recall.

            Both exact current revisions are updated independently, so this is not
            a cross-document transaction. An exact request replay returns the
            stored decision and completes one that reached only a single claim.
            """
            return await invoke(service.resolve, left, right, winner, authority, confirmed,
                                reason, citations, source_hashes, request_id,
                                write=True, operation='conflict_resolve', correction_actor=True)
