"""Unbound current exact-label traversal over authority-admitted evidence."""
from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass

from palimpsest.relationship_policy import RELATIONSHIP_VERSION, validate_policy
from palimpsest.retrieval import (
    normalize_query_support_input,
    query_support_clauses,
    query_support_decision,
    relation_query,
)

# Size limits for the authority's current text and entity-key projection.
_MAX_TEXT = 4096
_MAX_ENTITY_KEYS = 16


@dataclass(frozen=True)
class AdmittedCurrentWitness:
    """A projection from one pinned, scoped current read, not proof of admission.

    Only the authority may supply these rows: apply active/model, current
    validity at one instant, retention, canary and prefetch gates, and match
    the candidate version on realtime readback before constructing a witness.
    The caller must retain that version for final revalidation by revision ID.
    """

    revision_id: str
    namespace: str
    workspace: str
    content: str
    entity_keys: tuple[str, ...]

    def __post_init__(self):
        if not isinstance(self.revision_id, str) or not 1 <= len(self.revision_id) <= 64:
            raise ValueError('invalid witness revision id')
        if not isinstance(self.content, str) or not 1 <= len(self.content) <= _MAX_TEXT:
            raise ValueError('invalid witness content')
        if (not isinstance(self.entity_keys, tuple) or len(self.entity_keys) > _MAX_ENTITY_KEYS
                or any(not isinstance(key, str) or not 1 <= len(key) <= _MAX_TEXT
                       or key != key.casefold() or not key.strip() for key in self.entity_keys)):
            raise ValueError('invalid witness entity keys')


@dataclass(frozen=True)
class RelationshipChain:
    """One lexical support packet, not predicate entailment."""

    witness_ids: tuple[str, ...]
    bridges: tuple[str, ...]
    supported_clauses: tuple[int, ...]


@dataclass(frozen=True)
class RelationshipRecall:
    result_ids: tuple[str, ...]
    chains: tuple[RelationshipChain, ...]
    work: int
    expansions: int
    truncation_reasons: tuple[str, ...]


def _literal_label(label, text):
    # Both inputs are case-folded. Match the entire literal, including internal
    # space/punctuation, not a prefix, alias or component of a compound key.
    return re.search(r'(?<![\w/-])(?<!\w\.)' + re.escape(label) + r'(?![\w/-]|\.\w)', text) is not None


def recall_relationships(
    query: str,
    witnesses: Iterable[AdmittedCurrentWitness],
    *,
    namespace: str,
    workspace: str,
    policy: object,
    limit: int = 20,
    candidates_truncated: bool = False,
) -> RelationshipRecall:
    """Evaluate an ordered, bounded pool from one authority recall request.

    Candidate order breaks ties. An incomplete pool cannot establish a unique
    subject, so pass candidates_truncated when discovery was capped. Independent
    direct support still survives. Work covers input rows, label checks, path
    visits and neighbor inspections; expansions count queued path extensions.
    These are core counters, not native query, fetch, or SQLite VM-step budgets.

    Result IDs are capped, but each retained chain lists its entire witness in
    traversal order. Before using any result the caller must recheck eligibility
    and the exact version of every witness in its chain, even omitted ones, and
    drop a dependent chain on any mismatch. Citations and response-size limits
    belong to that boundary. This function performs no discovery or I/O.
    """
    if isinstance(policy, dict):
        if 'max_sql_steps' in policy:
            raise ValueError('unsupported relationship_policy field')
        if policy.get('version', RELATIONSHIP_VERSION) != RELATIONSHIP_VERSION:
            raise ValueError('only current relationship-v1 is supported')
    bounds = validate_policy(policy)
    if type(limit) is not int or limit < 1:
        raise ValueError('limit must be a positive integer')
    if not isinstance(query, str) or not query.strip() or len(query) > _MAX_TEXT:
        raise ValueError('invalid relationship query')

    query = normalize_query_support_input(query)
    clauses = query_support_clauses(query)
    cap = min(limit, bounds['max_results'])
    reasons = {'candidate_limit'} if candidates_truncated else set()
    work = expansions = 0
    result_ids: dict[str, None] = {}
    chains: list[RelationshipChain] = []

    def charge():
        nonlocal work
        if work >= bounds['max_work']:
            reasons.add('work_limit')
            return False
        work += 1
        return True

    def result():
        return RelationshipRecall(tuple(result_ids), tuple(chains), work, expansions, tuple(sorted(reasons)))

    def keep(path, bridges, newly_supported):
        new_ids = [ident for ident in path if ident not in result_ids]
        remaining = cap - len(result_ids)
        if len(new_ids) > remaining:
            reasons.add('result_limit')
        if new_ids and remaining:
            result_ids.update(dict.fromkeys(new_ids[:remaining]))
            chains.append(RelationshipChain(path, bridges, newly_supported))

    if not clauses:
        return result()

    rows: dict[str, AdmittedCurrentWitness] = {}
    direct: dict[str, tuple[int, ...]] = {}
    source = iter(witnesses)
    while work < bounds['max_work']:
        try:
            row = next(source)
        except StopIteration:
            break
        charge()
        if not isinstance(row, AdmittedCurrentWitness):
            raise TypeError('relationship traversal requires admitted current witnesses')
        if (row.namespace, row.workspace) != (namespace, workspace):
            continue
        ident = row.revision_id
        if ident in rows:
            raise ValueError('duplicate current witness id')
        rows[ident] = row
        supported = query_support_decision(query, [row.content]).supported_clauses
        direct[ident] = supported
        if supported:
            keep((ident,), (), supported)
    else:
        # Do not pull one more candidate solely to prove exhaustion.
        reasons.add('work_limit')
        return result()

    if candidates_truncated or not bounds['max_hops'] or not relation_query(query):
        return result()

    keys_by_id: dict[str, list[str]] = defaultdict(list)
    ids_by_key: dict[str, list[str]] = defaultdict(list)
    anchors: list[str] = []
    folded_query = query.casefold()
    for ident, row in rows.items():
        text = row.content.casefold()
        for key in sorted(set(row.entity_keys)):
            if not charge():
                return result()
            if not _literal_label(key, text):
                continue
            if _literal_label(key, folded_query):
                anchors.append(ident)
                if len(anchors) > 1:
                    return result()  # Multiple literal subjects or multiple rows for one subject.
            else:
                keys_by_id[ident].append(key)
                ids_by_key[key].append(ident)

    if not anchors:
        return result()
    seed = anchors[0]
    if len(clauses) > 1 and 0 not in direct[seed]:
        return result()

    queue: deque[tuple[tuple[str, ...], tuple[str, ...], tuple[int, ...]]] = deque([
        ((seed,), (), direct[seed]),
    ])
    while queue:
        if not charge():
            break
        path, bridges, previous = queue.popleft()
        supported = previous
        if bridges:
            supported = query_support_decision(query, [rows[ident].content for ident in path]).supported_clauses
            newly_supported = tuple(index for index in supported if index not in previous)
            if newly_supported:
                keep(path, bridges, newly_supported)
        if len(supported) == len(clauses):
            continue
        if len(bridges) >= bounds['max_hops']:
            reasons.add('hop_limit')
            continue
        for key in keys_by_id[path[-1]]:
            if key in bridges:
                continue
            for ident in ids_by_key[key]:
                if not charge():
                    return result()
                if ident in path:
                    continue
                if expansions >= bounds['max_expansions']:
                    reasons.add('expansion_limit')
                    break
                expansions += 1
                queue.append(((*path, ident), (*bridges, key), supported))
    return result()
