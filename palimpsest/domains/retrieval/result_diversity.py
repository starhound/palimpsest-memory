"""Opt-in presentation policy over already authorized, query-supported evidence.

Source labels are diversity hints, not independently verified authorities.
No dedup deletion, conflict resolution, or new support inference occurs here.
"""
import math
import re
from palimpsest.retrieval import ALIASES, TOKEN_RE, normalize

VERSION = 'result-diversity-v2'
LEGACY_VERSION = 'result-diversity-v1'
MODIFIER_VERSION = 'result-diversity-v3'
INVENTORY_VERSION = 'result-diversity-v4'
DEFAULTS = {'version': VERSION, 'candidate_limit': 256, 'relevance_floor': 0.5}
MAX_SQL_STEPS = 200000

# Closed terminal object-NP grammar, never a sorted sentence suffix. Only the
# two intersective modifiers durable/local may move around a database engine.
# The complete prefix and compound head stay ordered. Raw punctuation must not
# hide a clause or attachment boundary. All other prose retains ordered v2.
_REPLICA_OBJECT = re.compile(
    r'[a-z][a-z0-9]*(?: [a-z][a-z0-9]*){0,31} uses '
    r'(?:sqlite3?|postgresql|durable|local) '
    r'(?:sqlite3?|postgresql|durable|local) '
    r'(?:sqlite3?|postgresql|durable|local) (?:database|db) replica\.?')


def validate_policy(value, limit):
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError('unsupported diversity_policy')
    policy = dict(DEFAULTS, **value)
    if policy['version'] not in (LEGACY_VERSION, VERSION, MODIFIER_VERSION, INVENTORY_VERSION):
        raise ValueError('unsupported diversity_policy version')
    cap = policy['candidate_limit']
    if type(cap) is not int or not 1 <= cap <= 256:
        raise ValueError('candidate_limit must be an integer between 1 and 256')
    if type(limit) is not int or not 1 <= limit <= cap:
        raise ValueError('limit must be between 1 and candidate_limit')
    floor = policy['relevance_floor']
    if type(floor) not in (int, float) or not math.isfinite(floor) or not 0.5 <= floor <= 1:
        raise ValueError('relevance_floor must be finite between 0.5 and 1')
    return policy


def _signature(row, version):
    text = row['content']
    # Never compare truncated content as though it were the whole claim.
    if len(text) > 4096 or len(text.encode('utf-8')) > 4096:
        return ()
    result = tuple(TOKEN_RE.findall(normalize(text)))
    if len(result) > 128:
        return ()
    if version in (VERSION, MODIFIER_VERSION, INVENTORY_VERSION):
        # Only the retrieval layer's declared lexical aliases, in order. Do not
        # use query_support_tokens: it drops function words and qualifiers.
        result = tuple(part for token in result
                       for part in ALIASES.get(token, token).split())
    if (version == MODIFIER_VERSION and len(result) <= 128
            and _REPLICA_OBJECT.fullmatch(normalize(text))):
        modifiers = result[-5:-2]
        # Exactly one engine and both modifiers, each once. No removal of
        # negation, qualifiers, quantities, arguments or additional clauses.
        for engine in ('sqlite', 'postgresql'):
            if len(modifiers) == 3 and set(modifiers) == {engine, 'durable', 'local'}:
                return result[:-5] + (engine, 'durable', 'local', 'database', 'replica')
    return result if len(result) <= 128 else ()


def _crowded_inventories(signatures, sources, relevance):
    """Lexical coverage bins, NOT claim families or evidence identities.

    Only same-label, exactly equal packet-relevance rows share a bin. Three
    distinct complete ordered presentations are needed before inventory
    balancing activates; a mere pair of relation alternatives is untouched.
    Counts preserve every token/value. Numeric and explicit negative forms
    abstain from this tie-break. No similarity threshold or prose parser.
    """
    bins = {}
    blocked = {'no', 'not', 'never', 'neither', 'nor', 'without', 'cannot', 't'}
    for ident, signature in signatures.items():
        if (not signature or blocked.intersection(signature)
                or any(not token.isalpha() for token in signature)):
            continue
        key = (sources[ident], relevance[ident], tuple(sorted(signature)))
        bins.setdefault(key, []).append(ident)
    return {ident: key for key, ids in bins.items()
            if len({signatures[i] for i in ids}) >= 3 for ident in ids}


def select(rows, limit, policy, *, work_check=None):
    """Greedy source-aware novelty, preserving a packet BM25 relevance floor.

    Compare each candidate to each selected row once: <=384^2 comparisons,
    each over <=128 tokens. Similarity is never a claim-equivalence judgment.
    """
    by_id = {r['id']: r for r in rows}
    relevance = {r['id']: max((float(by_id[i].get('score') or 0)
        for i in r['query_support_evidence_ids'] if i in by_id), default=0)
        for r in rows}
    best = max(relevance.values(), default=0)
    if best <= 0:
        return []  # No finite positive lexical ranking signal, no promotion.
    remaining = {r['id']: r for r in rows
                 if relevance[r['id']] >= best * policy['relevance_floor']}
    signatures = {}
    for ident, row in remaining.items():
        if work_check is not None:
            work_check()
        signatures[ident] = _signature(row, policy['version'])
    # Exact labels only. Missing labels do not imply a common source.
    sources = {i: r.get('source') or ('unknown', i) for i, r in remaining.items()}
    repeats = dict.fromkeys(remaining, 0)
    source_counts = dict.fromkeys(remaining, 0)
    inventory_mode = policy['version'] == INVENTORY_VERSION
    inventories = (_crowded_inventories(signatures, sources, relevance)
                   if inventory_mode else {})
    inventory_counts = dict.fromkeys(inventories.values(), 0)
    selected = []
    while remaining and len(selected) < limit:
        if work_check is not None:
            work_check()
        ident = min(remaining, key=lambda i: (
            repeats[i], source_counts[i], -relevance[i],
            inventory_counts.get(inventories.get(i), 0), i))
        row = dict(remaining.pop(ident))
        row['diversity'] = dict(policy, relative_relevance=relevance[ident] / best,
            same_source_near_duplicates=repeats[ident], same_source_results=source_counts[ident],
            candidate_window='bounded_not_exhaustive', ranking='repetition_then_source_count_then_packet_bm25',
            source_policy='exact_label_not_verified_independence')
        if inventory_mode:
            row['diversity'].update(
                same_source_tied_inventory_results=inventory_counts.get(inventories.get(ident), 0),
                inventory_policy='three_ordered_presentations_exact_source_and_relevance_not_claim_identity',
                ranking='repetition_then_source_count_then_packet_bm25_then_tied_inventory_count')
            if ident in inventories:
                inventory_counts[inventories[ident]] += 1
        selected.append(row)
        for other in remaining:
            if work_check is not None:
                work_check()
            if sources[other] != sources[ident]:
                continue
            source_counts[other] += 1
            a, b = signatures[ident], signatures[other]
            # A changed value, number, negation or qualifier may be independent
            # evidence. Do not call it redundant merely for high token overlap.
            if a and b and a == b:
                repeats[other] += 1
    return selected
