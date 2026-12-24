"""Opt-in scoped retrieval. Callers own authorization, snapshots and transactions."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from time import monotonic, time

Scope = tuple[str, str, str]
Ref = dict[str, str]
Retriever = Callable[[Scope, str, int, float], Iterable[Ref]]


def _text(value, limit=512):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or '\0' in value:
        raise ValueError('invalid string')
    value.encode('utf-8')
    return value


def _key(row):
    if not isinstance(row, dict):
        raise ValueError('expected record')
    return _text(row.get('id')), _text(row.get('revision'))


def _ref(key):
    return dict(zip(('id', 'revision'), key, strict=False))


def _snapshot(scope, payload):
    if not isinstance(scope, tuple) or len(scope) != 3:
        raise ValueError('invalid scope')
    owner = json.dumps([_text(part) for part in scope])
    if not isinstance(payload, dict) or not isinstance(payload.get('records'), list):
        raise ValueError('records required')
    live = {}
    for row in payload['records']:
        key, rev = _key(row)
        if key in live or not isinstance(row.get('content'), str):
            raise ValueError('ambiguous or incomplete snapshot')
        for fields in (row, row.get('metadata', {})):
            if not isinstance(fields, dict) or fields.get('scope', list(scope)) != list(scope):
                raise ValueError('scope mismatch')
            for field, expected in zip(('namespace', 'workspace', 'principal'), scope, strict=False):
                if fields.get(field, expected) != expected:
                    raise ValueError('scope mismatch')
        live[key] = rev
    return owner, live


def _current(ref, live):
    key = _key(ref)
    if len(ref) != 2 or live.get(key[0]) != key[1]:
        raise ValueError('invalid or unavailable reference')
    return key


def _budget(payload, field, default, maximum):
    n = payload.get(field, default)
    if type(n) is not int or not 0 <= n <= maximum:
        raise ValueError(f'invalid {field}')
    return n


def _classify(query):
    if re.search(r'\b(latest|recent|today|yesterday|before|after|when|last)\b', query, re.I):
        return 'temporal'
    if re.search(r'\b(why|how|similar|explain|meaning)\b', query, re.I):
        return 'semantic'
    return 'lexical'


def _channel(name):
    if not re.fullmatch('[a-z][a-z0-9_.-]*', _text(name, 64)):
        raise ValueError('invalid channel')
    return name


def _fuse(rows, live, weight, scores, quota, deadline):
    seen = set()
    iterator = iter(rows)
    for rank in range(1, quota + 1):
        if monotonic() >= deadline:
            break
        try:
            row = next(iterator)
        except StopIteration:
            break
        if monotonic() >= deadline:
            break
        try:
            key = _current(row, live)
        except ValueError:
            continue
        if key not in seen:
            scores[key] += weight / (20 + rank)
            seen.add(key)


def _schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS cog_router_votes (
        owner TEXT NOT NULL, event TEXT NOT NULL, kind TEXT NOT NULL,
        channel TEXT NOT NULL, source TEXT NOT NULL, rev TEXT NOT NULL,
        delta REAL NOT NULL, at REAL NOT NULL, undone INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(owner, event))''')
    db.execute('''CREATE INDEX IF NOT EXISTS cog_router_recent_votes
                  ON cog_router_votes(owner, kind, undone, at)''')
    db.execute('''CREATE TABLE IF NOT EXISTS cog_router_edges (
        owner TEXT NOT NULL, session TEXT NOT NULL, event TEXT NOT NULL,
        source TEXT NOT NULL, rev TEXT NOT NULL, target TEXT NOT NULL,
        target_rev TEXT NOT NULL, at REAL NOT NULL,
        PRIMARY KEY(owner, session, event))''')
    db.execute('''CREATE INDEX IF NOT EXISTS cog_router_recent_edges
                  ON cog_router_edges(owner, session, source, rev, at)''')


def _context(db, owner, live, op, data, emit=None):
    session = _text(data.get('session'))
    source = _current(data.get('source'), live)
    now = time()
    if op == 'transition':
        event = _text(data.get('event_id'))
        target = _current(data.get('target'), live)
        if target == source:
            raise ValueError('expected distinct contexts')
        cursor = db.execute('''INSERT INTO cog_router_edges
            (owner,session,event,source,rev,target,target_rev,at) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(owner,session,event) DO NOTHING''',
            (owner, session, event, *source, *target, now))
        return {'changed': cursor.rowcount == 1}

    limit = _budget(data, 'limit', 3, 16)
    support = _budget(data, 'min_support', 2, 512)
    if support < 2:
        raise ValueError('at least two observations required')
    if not limit:
        return {'refs': []}
    rows = db.execute('''SELECT target,target_rev,at FROM cog_router_edges
        WHERE owner=? AND session=? AND source=? AND rev=? AND at>? AND at<=?
        ORDER BY at DESC, rowid DESC LIMIT 512''', (owner, session, *source, now - 3600, now))
    counts = Counter()
    expiry = {}
    for k, r, at in rows:
        if live.get(k) == r:
            counts[k, r] += 1
            if counts[k, r] == support:
                # The support-th newest event determines when support falls below threshold.
                expiry[k, r] = at + 3600
    # Counter preserves first occurrence, so ties favor the most recent observation.
    refs = []
    for key, n in counts.most_common(limit):
        if n >= support:
            ttl = expiry[key] - time()
            if 0 < ttl <= 3600:
                if emit is not None:
                    emit(session, _ref(key), ttl)
                refs.append(_ref(key))
    return {'refs': refs}


def warm(db: sqlite3.Connection, scope: Scope, payload: dict,
         cache: Callable[[Scope, str, Ref, float], None]) -> dict:
    """Call a trusted scoped cache warmer for each eligible prediction (TTL in seconds)."""
    owner, live = _snapshot(scope, payload)
    _schema(db)
    return _context(db, owner, live, 'prefetch', payload,
                    lambda session, ref, ttl: cache(scope, session, ref, ttl))


def _vote(db, owner, live, op, data):
    event = _text(data.get('event_id'))
    if op == 'undo':
        cursor = db.execute('''UPDATE cog_router_votes SET undone=1
                               WHERE owner=? AND event=? AND undone=0''', (owner, event))
    else:
        kind = _classify(_text(data.get('query'), 8192))
        channel = _channel(data.get('channel'))
        key = _current(data.get('ref'), live)
        if type(data.get('helpful')) is not bool:
            raise ValueError('explicit helpful boolean required')
        delta = 0.5 if data['helpful'] else -0.5
        cursor = db.execute('''INSERT INTO cog_router_votes
            (owner,event,kind,channel,source,rev,delta,at) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(owner,event) DO NOTHING''',
            (owner, event, kind, channel, *key, delta, time()))
    return {'changed': cursor.rowcount == 1}


def _weights(db, owner, live, kind, names):
    # Replay instead of mutating a clipped aggregate: undo and revocation are exact.
    weights = {_channel(k): 1.25 if k == kind else 1.0 for k in names}
    now = time()
    rows = db.execute('''SELECT channel,source,rev,delta,at FROM cog_router_votes
        WHERE owner=? AND kind=? AND undone=0 AND at<=?
        ORDER BY at DESC, rowid DESC LIMIT 512''', (owner, kind, now))
    for channel, source, rev, delta, at in rows:
        if channel in weights and live.get(source) == rev:
            weights[channel] += delta * 2 ** ((at - now) / 604800)
    return {k: max(0.25, min(2.0, v)) for k, v in weights.items()}


def dispatch(db: sqlite3.Connection, scope: Scope, op: str, payload: dict) -> dict:
    """See docs/cog_router.md for JSON schemas. Invalid requests raise ValueError."""
    if op != 'route':
        owner, live = _snapshot(scope, payload)
        if op != 'prefetch' and payload.get('confirmed') is not True:
            raise ValueError('explicit confirmation required')
        _schema(db)
        if op in ('transition', 'prefetch'):
            return _context(db, owner, live, op, payload)
        if op == 'forget':
            if payload.keys() != {'records', 'confirmed'}:
                raise ValueError('forget only supports a full scope reset')
            votes = db.execute('DELETE FROM cog_router_votes WHERE owner=?', (owner,))
            edges = db.execute('DELETE FROM cog_router_edges WHERE owner=?', (owner,))
            return {'deleted': votes.rowcount + edges.rowcount}
        if op in ('feedback', 'undo'):
            return _vote(db, owner, live, op, payload)
        raise ValueError('unknown operation')
    rankings = payload.get('rankings') if isinstance(payload, dict) else None
    if not isinstance(rankings, dict) or len(rankings) > 64 or not all(
            isinstance(v, list) for v in rankings.values()):
        raise ValueError('expected ranked lists')
    providers = {name: (lambda *args, rows=rows: rows) for name, rows in rankings.items()}
    return retrieve(db, scope, payload, providers)


def retrieve(db: sqlite3.Connection, scope: Scope, payload: dict,
             retrievers: Mapping[str, Retriever]) -> dict:
    """Invoke trusted providers with (scope, query, candidate quota, monotonic deadline)."""
    start = monotonic()
    owner, live = _snapshot(scope, payload)
    query = _text(payload.get('query'), 8192)
    kind = _classify(query)
    if len(retrievers) > 64 or not all(map(callable, retrievers.values())):
        raise ValueError('invalid retrievers')
    _schema(db)
    weights = _weights(db, owner, live, kind, retrievers)
    order = sorted(weights, key=lambda k: (-weights[k], k))
    remaining = _budget(payload, 'max_candidates', 60, 1024)
    limit = _budget(payload, 'limit', 10, 100)
    deadline = start + _budget(payload, 'timeout_ms', 1000, 60000) / 1000
    selected = order[:min(remaining, _budget(payload, 'max_routes', 3, 16))]
    scores = Counter()
    routes = []
    timeouts = []
    for i, name in enumerate(selected):
        if not live or not limit or monotonic() >= deadline:
            break
        routes.append(name)
        count = len(selected) - i
        quota = (remaining + count - 1) // count
        remaining -= quota
        try:
            rows = retrievers[name](scope, query, quota, deadline)
            _fuse(rows, live, weights[name], scores, quota, deadline)
        except TimeoutError:
            timeouts.append(name)
    keys = sorted(scores, key=lambda k: (-scores[k], k))
    return dict(query_class=kind, weights=weights, routes=routes, timeouts=timeouts,
                timed_out=monotonic() >= deadline, refs=list(map(_ref, keys[:limit])))
