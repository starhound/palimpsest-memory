"""Read-only, bounded likely-duplicate review over canonical semantic_candidates.

No embeddings, provider calls, fuzzy similarity, transitive clustering, new store,
or authority inference. Rules intentionally trade recall for reviewable evidence.
"""
import hashlib
import json
import re

from .candidate_duplicate_schema import validate_optional as validate_dismissal_schema
from palimpsest.domains.knowledge.source_turns import actor_key

VERSION = 'candidate-duplicates-v1'
MAX_CONTENT = 4096
# Only these first-person preference frames are interchangeable. The complete
# value remains case/punctuation/order/negation sensitive; no token deletion.
PREFERENCE = re.compile(r'^(?:I prefer|[Mm]y preference is|I have a preference for) (.+)$')


def _bounded(value, name, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f'{name} must be an integer between 1 and {maximum}')
    return value


def _signature(content):
    if not content or len(content) > MAX_CONTENT:
        return None
    normalized = ' '.join(content.split())
    if not normalized:
        return None
    preference = PREFERENCE.fullmatch(normalized)
    return ('preference', preference.group(1)) if preference else ('exact', normalized)


def review(store, limit=50, scan_limit=200, principal=None, *, db=None, internal=False):
    if db is None:
        # Keep the optional-schema check, candidate window, and dismissal
        # lookups on one admitted snapshot when called directly or from a
        # transport that did not already establish a read session.
        with store.read_session():
            with store._connection() as snapshot:
                return review(store, limit=limit, scan_limit=scan_limit,
                              principal=principal, db=snapshot, internal=internal)
    limit = _bounded(limit, 'limit', 100)
    scan_limit = _bounded(scan_limit, 'scan_limit', 500)
    if principal is not None and principal.workspace != store.workspace:
        raise PermissionError('candidate scope not available')
    # Filter authorization BEFORE applying the window, including unlinked manual
    # candidates (candidate_list's legacy shared-unlinked behavior is not reused).
    query = '''SELECT c.id,substr(c.content,1,4097) AS content,c.category,
                      c.agent,c.deployment,c.claim_type,c.proposed_scope,c.source_turn_id,
                      substr(c.source,1,512) AS source,r.actor_json,
                      s.conversation_id,s.session_id,s.turn_id,s.observed_at,
                      s.extractor_version,s.content_hash,s.redaction
               FROM semantic_candidates c
               LEFT JOIN source_turns s ON s.id=c.source_turn_id
                    AND s.namespace=c.namespace AND s.workspace=c.workspace
               LEFT JOIN source_turn_receipts r ON r.source_turn_id=s.id
               WHERE c.namespace=? AND c.workspace=? AND c.status='pending'
                 AND (c.expires_at IS NULL OR julianday(c.expires_at)>julianday('now'))'''
    params = [store.namespace, store.workspace]
    if principal is not None:
        query += ''' AND ((c.source_turn_id IS NOT NULL AND r.actor_json=?)
                      OR (c.source_turn_id IS NULL AND c.agent=? AND c.deployment=?))'''
        params.extend([json.dumps(actor_key(principal)), principal.agent, principal.deployment])
    query += ' ORDER BY c.created_at DESC,c.id ASC LIMIT ?'
    params.append(scan_limit + 1)
    dismissal_schema = validate_dismissal_schema(db)
    rows = [dict(row) for row in db.execute(query, params).fetchall()]
    truncated = len(rows) > scan_limit
    rows = rows[:scan_limit]
    buckets = {}
    skipped = 0
    for row in rows:
        signature = _signature(row['content'])
        if row['source_turn_id']:
            # Legacy missing receipts and quarantined evidence never acquire an
            # inferred owner just because mutable candidate labels claim one.
            owner = row['actor_json']
            eligible = owner is not None and row['redaction'] == 'none'
        else:
            # An administrator may review multiple owners, never combine them.
            eligible = bool(row['agent']) and row['deployment'] is not None
            owner = json.dumps(['principal', row['agent'], row['deployment'], store.workspace])
        if not eligible or signature is None:
            skipped += 1
            continue
        key = (owner, row['category'], row['claim_type'], row['proposed_scope'], signature)
        buckets.setdefault(key, []).append(row)
    groups = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda row: row['id'])
        ids = [row['id'] for row in members]
        member_hashes = {row['id']: hashlib.sha256(row['content'].encode('utf-8')).hexdigest()
                         for row in members}
        group_id = hashlib.sha256(json.dumps(
            [VERSION, [[ident, member_hashes[ident]] for ident in ids]],
            separators=(',', ':')).encode()).hexdigest()
        exact = len({' '.join(row['content'].split()) for row in members}) == 1
        links = []
        for row in members:
            evidence = None
            if row['source_turn_id']:
                evidence = {name: row[name] for name in ('conversation_id', 'session_id', 'turn_id', 'observed_at', 'extractor_version', 'content_hash')}
            links.append(dict(candidate_id=row['id'],
                              statement_sha256=member_hashes[row['id']],
                              candidate_link={'operation': 'candidate_inspect', 'args': {'id': row['id']}},
                              source_turn_id=row['source_turn_id'], source=row['source'],
                              provenance_status='immutable_source_receipt' if evidence else 'unlinked_candidate',
                              evidence=evidence))
        owner_hash = hashlib.sha256(str(owner).encode('utf-8')).hexdigest()
        dismissed = dismissal_schema and bool(db.execute(
            '''SELECT 1 FROM candidate_duplicate_dismissals
               WHERE namespace=? AND workspace=? AND owner_hash=?
                 AND rules_version=? AND group_id=? LIMIT 1''',
            (store.namespace, store.workspace, owner_hash, VERSION, group_id)).fetchone())
        if dismissed:
            continue
        groups.append(dict(group_id=group_id, member_hashes=member_hashes,
                           _owner_hash=owner_hash,
                           assessment='likely_duplicate_requires_review',
                           reason='whitespace_exact_v1' if exact else 'explicit_preference_frame_v1',
                           members=links))
    groups.sort(key=lambda group: group['group_id'])
    if not internal:
        for group in groups:
            group.pop('_owner_hash', None)
    return dict(rules_version=VERSION, scope={'namespace': store.namespace, 'workspace': store.workspace},
                review_only=True, uncertainty='Conservative lexical rules, not semantic equivalence or authority; review every source before an explicit decision.',
                limit=limit, scan_limit=scan_limit, scanned_candidates=len(rows),
                skipped_candidates=skipped, scan_truncated=truncated,
                groups_truncated=len(groups) > limit, groups=groups[:limit],
                abstention_reason=None if groups else 'no_likely_duplicates_in_window')
