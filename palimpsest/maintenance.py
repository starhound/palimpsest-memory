"""Local operator maintenance review. No writes, execution or approval path."""
import argparse
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
import os
from .authority_client import AuthorityClient
from itertools import combinations

from .capture_consent import require_candidate
from .source_turns import approval_evidence
from .store import Store


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _facts(store, db, now, limit):
    knowledge, params = store._knowledge_access_sql(db)
    return [dict(row) for row in db.execute(f"""
        SELECT m.* FROM memories m
        WHERE m.namespace=? AND m.workspace=? AND m.status='active'
          AND m.memory_type IN ('fact','preference') AND m.superseded_by IS NULL
          AND (m.memory_type!='preference' OR m.preference_state='active')
          AND m.visibility IN ('global','workspace') AND m.source!='canary'
          AND m.category NOT IN ('secret','prompt_injection','do_not_remember','deleted','query_negative')
          AND COALESCE(m.conflict_status,'')!='resolved_alternative'
          AND length(m.content) BETWEEN 1 AND 4096
          AND ({store._temporal_eligibility_sql()}) AND ({knowledge})
        ORDER BY m.created_at DESC, m.id LIMIT ?
    """, (store.namespace, store.workspace, now, now, now, *params, limit + 1))]


def _promotions(store, db, now, limit, evidence, propose):
    candidates = db.execute('''
        SELECT c.id, s.id AS turn_id, r.receipt_json
        FROM semantic_candidates c JOIN source_turns s ON s.id=c.source_turn_id
          AND s.namespace=c.namespace AND s.workspace=c.workspace AND s.candidate_id=c.id
        JOIN source_turn_receipts r ON r.source_turn_id=s.id
        WHERE c.namespace=? AND c.workspace=? AND c.status='pending'
          AND s.redaction='none' AND c.proposed_scope='workspace'
          AND c.category IN ('general','preference')
          AND (c.expires_at IS NULL OR julianday(c.expires_at)>julianday(?))
        ORDER BY c.created_at DESC, c.id LIMIT ?
    ''', (store.namespace, store.workspace, now, limit + 1)).fetchall()
    for item in candidates[:limit]:
        try:
            row, _ = approval_evidence(store, db, item['id'], None)
            policy = require_candidate(store, db, row)
        except PermissionError:
            continue
        receipt = json.loads(item['receipt_json'])
        consent = receipt['evidence'].get('consent', {})
        if (policy['explicit'] is not True or consent.get('explicit') is not True
                or policy['version'] != consent.get('version')):
            continue
        evidence[item['id']] = dict(id=item['id'], source_turn_id=item['turn_id'],
                                    consent_version=policy['version'],
                                    fingerprint=_digest([dict(row), receipt]))
        propose('promotion', [row], 'inspect_receipt_and_request_human_approval', 1.0)
    return len(candidates) > limit


def _time(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _features(row):
    text = ' '.join(row['content'].casefold().split())
    slot = re.fullmatch(r'(.{1,120}?) (is|are|uses|prefers) (.+)', text)
    tokens = set(re.findall(r'\w+', text))
    positive = re.sub(r'\b(?:not|never|no)\s+', '', text)
    return slot.groups()[:2] if slot else None, tokens, positive, text


def _pairs(members, propose):
    features = {m['id']: _features(m) for m in members}
    for a, b in combinations(members, 2):
        ka, ta, pa, sa = features[a['id']]
        kb, tb, pb, sb = features[b['id']]
        if sa != sb and ((ka and ka == kb) or pa == pb):
            propose('contradiction', [a, b], 'verify_competing_values', 0.8 if pa == pb else 0.6)
            if (a['source'] == b['source'] and a['t_valid'] is not None and b['t_valid'] is not None
                    and _time(a['t_valid']) != _time(b['t_valid'])):
                ordered = sorted([a, b], key=lambda r: _time(r['t_valid']))
                propose('supersession', ordered, 'verify_newer_replaces_older', 0.5)
        elif len(ta & tb) >= 4 and not (ta ^ tb) & {'not', 'never', 'no', 'without'}:
            similarity = len(ta & tb) / len(ta | tb)
            if similarity >= 0.8:
                propose('near_duplicate', [a, b], 'compare_before_consolidating', round(similarity, 4))


def review_native(client, limit=100):
    return review(client, limit, native=True)


def _native_rows(client, scope, limit):
    client.health()
    rows, seen = [], set()
    while len(seen) < limit:
        offset = len(seen)
        page_size = min(25, limit - offset)
        page = client.call('memory_browse', {'limit': page_size, 'offset': offset})
        batch = page.get('results')
        if not isinstance(batch, list) or len(batch) > page_size or 'next_offset' not in page:
            raise ValueError('invalid page')
        cursor = page['next_offset']
        if cursor is not None and (not batch or type(cursor) is not int or cursor != offset + len(batch)):
            raise ValueError('invalid cursor')
        for record in batch:
            if (not isinstance(record, dict) or any(record.get(k) != v for k, v in scope.items())
                    or record.get('status') != 'active' or not re.fullmatch('[a-f0-9]{32,64}', record.get('id', ''))
                    or record['id'] in seen):
                raise ValueError('invalid scoped result')
            seen.add(record['id'])
            if (record['category'] not in ('general', 'fact', 'preference')
                    or record['source'] == 'canary' or not 1 <= len(record['content']) <= 4096):
                continue
            stamp = _time(record['updated_at'])
            if stamp.tzinfo is None:
                raise ValueError('timestamp missing offset')
            # Browse exposes modification time, not the effective date of the claim.
            rows.append(dict(record, stale_status=None, t_valid=None, visibility='workspace',
                             owner_agent=record['source'], owner_deployment=None,
                             memory_type='preference' if record['category']=='preference' else 'fact'))
        if cursor is None:
            return rows, False
    return rows, True


def review(store, limit=100, *, native=False):
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError('limit must be 1..200')
    scope = dict(namespace=store.namespace, workspace=store.workspace)
    proposals = []
    evidence = {}

    def propose(kind, rows, action, confidence):
        ids = [row['id'] for row in rows]
        key = _digest(['maintenance-v1', scope, kind, [evidence[i]['fingerprint'] for i in ids], action])
        proposals.append(dict(id=key, kind=kind, ids=ids, action=action,
                              confidence=confidence, status='needs_human_review',
                              undo={'remove': key}))

    if native:
        now = datetime.now(timezone.utc).isoformat()
        rows, more = _native_rows(store, scope, limit)
        # Browse breaks timestamp ties by internal document order, which can change
        # on replay. Keep newest-first order but stabilize proposal membership and IDs.
        rows.sort(key=lambda row: row['id'])
        rows.sort(key=lambda row: _time(row['updated_at']), reverse=True)
    else:
        with store.read_session(), store._connection() as db:
            now = store._now(db)
            rows = _facts(store, db, now, limit)
            more = _promotions(store, db, now, limit, evidence, propose)
    groups = defaultdict(list)
    comparisons = defaultdict(list)
    for row in rows[:limit]:
        anchor = row['updated_at'] if native else row['t_valid']
        if row['stale_status'] == 'revalidated':
            anchor = row['stale_checked_at']
        days = max(0, (_time(now) - _time(anchor)).days)
        weight = round(2 ** (-days / 180), 6)
        evidence[row['id']] = dict(id=row['id'], fingerprint=_digest(row),
                                   freshness_weight=weight, age_days=days,
                                   valid_from=row['t_valid'], source_hash=_digest(row['source']),
                                   provenance_status=row.get('provenance_status'))
        if native:
            evidence[row['id']]['updated_at'] = row['updated_at']
        if days >= 180 and row['memory_type'] == 'fact':
            propose('stale_decay', [row], 'revalidate_before_relying', 1 - weight)
        if row['stale_status'] in ('superseded', 'unverifiable'):
            continue
        boundary = tuple(row[k] for k in ('visibility', 'owner_agent', 'owner_deployment',
                                          'memory_type', 'category'))
        bucket = groups[boundary, row['content']]
        if not bucket:
            comparisons[boundary].append(row)
        bucket.append(row)
    for members in groups.values():
        if len(members) > 1:
            propose('duplicate', members, 'consolidate_references_keep_originals', 1.0)
    for members in comparisons.values():
        _pairs(members, propose)
    return dict(scope=scope, as_of=now, read_only=True, truncated=more or len(rows) > limit,
                evidence=evidence, proposals=proposals)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--db')
    mode.add_argument('--endpoint')
    for name in ('namespace', 'workspace'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--limit', type=int, default=100)
    parser.add_argument('--dismiss', action='append', default=[], metavar='ID',
                        help='withdraw a current proposal from this report only; repeatable')
    args = parser.parse_args(argv)
    try:
        if args.endpoint is not None:
            client = AuthorityClient(args.endpoint, args.namespace, args.workspace,
                                     os.getenv('PALIMPSEST_REVIEW_READ_TOKEN', ''))
            report = review_native(client, args.limit)
        else:
            store = Store(args.db, args.namespace, args.workspace, read_only=True, initialize=False)
            report = review(store, args.limit)
    except (OSError, ValueError, sqlite3.Error, RuntimeError):
        parser.error('review unavailable: check existing database, schema, scope and limit (1..200)')
    dismissed = set(args.dismiss)
    if dismissed - {p['id'] for p in report['proposals']}:
        parser.error('unknown or stale proposal; refresh review')
    report['dismissed'] = sorted(dismissed)
    report['proposals'] = [p for p in report['proposals'] if p['id'] not in dismissed]
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
