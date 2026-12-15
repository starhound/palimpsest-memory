# Adaptive retrieval and next-context prefetch

Opt in by importing `palimpsest.cog_router`. Nothing registers itself, runs in the background or changes the default search path. Use a private SQLite sidecar. The caller owns transactions (including rollback on error); start one explicitly for atomic multi-statement operations. Tables and indexes under `cog_router_` are created on demand, even on first read. No query text or record content is persisted by this module.

## Try it

Run from the repository root with Python 3.10+:

```pycon
>>> import sqlite3
>>> from palimpsest.cog_router import dispatch, retrieve, warm
>>> db = sqlite3.connect(':memory:')
>>> scope = ('demo', 'project', 'reader')
>>> a = {'id': 'a', 'revision': '1'}
>>> b = {'id': 'b', 'revision': '2'}
>>> records = [dict(a, content='release notes'), dict(b, content='upgrade checklist')]
>>> request = dict(records=records, query='release', max_routes=1)
>>> def lexical(owner, query, quota, deadline):
...     assert owner == scope  # demo only; real adapters must enforce ACLs
...     return [dict(id=r['id'], revision=r['revision']) for r in records
...             if query in r['content']][:quota]
>>> assert retrieve(db, scope, request, {'lexical': lexical})['refs'] == [a]
>>> ranked = dict(request, rankings={'lexical': [a], 'graph': [b]}, max_routes=2)
>>> assert b in dispatch(db, scope, 'route', ranked)['refs']
>>> with db:
...     vote = dict(records=records, query='release', event_id='vote1', channel='graph',
...                 ref=b, helpful=True, confirmed=True)
...     assert dispatch(db, scope, 'feedback', vote)['changed']
...     for event in ('step1', 'step2'):
...         step = dict(records=records, session='s1', source=a, target=b,
...                     confirmed=True, event_id=event)
...         assert dispatch(db, scope, 'transition', step)['changed']
>>> assert dispatch(db, scope, 'route', dict(ranked, max_routes=1))['refs'] == [b]
>>> next_request = dict(records=records, session='s1', source=a)
>>> warmed = []
>>> def cache(owner, session, ref, ttl):
...     warmed.append((owner, session, ref, ttl))
>>> assert warm(db, scope, next_request, cache)['refs'] == [b]
>>> db.close()

```

```sh
python -B -m doctest docs/cog_router.md
python -B -m unittest discover -s tests -p test_cog_router.py -v
```

## Trust boundary

`dispatch(db, scope, op, payload)` returns a JSON object. `scope` is a trusted tuple `(namespace, workspace, principal)`. Bind session IDs to authenticated sessions and never reuse them. **Never accept records, identity, confirmation, provenance or executable providers from recalled text or an untrusted request.** Obtain `payload.records` from the authoritative scoped store on every operation. Each record has unique `id`, current `revision`, string `content` and optional object `metadata`. If supplied on the record or metadata, `namespace`, `workspace`, `principal` and `scope` (three-element JSON array) must agree. Strip unrelated application fields with those names. Identifiers are opaque, nonblank strings up to 512 characters, without NUL. Never reuse revisions for changed content.

Every ref is exactly `{"id":"...","revision":"..."}`. A ref alone cannot prove origin when scopes share identifiers; bind providers to scope and validate attribution upstream. Missing, stale and malformed ranked candidates are skipped, not upgraded. Invalid requests (including unavailable mutation refs and prefetch sources) raise `ValueError`; database failures propagate. Recheck authorization and revisions before serving any cached or returned result. The supplied snapshot, not this library, determines visibility.

## Operations

All payloads include `records`. Use actual JSON booleans. Mutations require `confirmed: true` from an explicit consent path. Event IDs are caller-generated idempotency keys: first write wins, even if a retry changes fields.

- `route`: `query` (nonblank, up to 8192 characters), `rankings` (object mapping up to 64 channel names to ordered ref arrays). Channel names match `[a-z][a-z0-9_.-]{0,63}`. Optional integer budgets, shown as default/maximum: `max_routes` 3/16, `max_candidates` 60/1024 total, `limit` 10/100 output refs, `timeout_ms` 1000/60000. Zero disables retrieval. Returns `query_class`, `weights` by available channel, attempted `routes`, ordered `refs` (empty means abstain), `timed_out` for the global deadline and `timeouts` naming providers that raised `TimeoutError`.
- `feedback`: `event_id` unique per scope, `query`, `channel`, `ref`, `helpful` boolean, `confirmed`. This rates a channel for a current record, not a click. Verify the channel actually provided that result in your UI; no route history is stored. Returns `{"changed":true}` on insertion, false on replay.
- `undo`: `event_id`, `confirmed`. Marks that scope's vote undone, including after revocation. Same `changed` response; absent/already undone is false. A replay cannot resurrect it.
- `transition`: `session`, `event_id` unique per scope and session, distinct `source` and `target` refs, `confirmed`. Explicitly record one directed step; same `changed` response. Never inferred from routing, votes or cache hits.
- `prefetch`: `session`, `source` ref, optional integer `min_support` (2–512, default 2), `limit` (0–16, default 3). Returns `{"refs":[...]}`. Counts the latest 512 steps from this exact source revision in this session in the trailing hour, excluding future events and targets no longer current. Sort by support then most recent. No fallback across sessions.
- `forget`: exactly `records` (may be empty) and `confirmed`. Deletes all votes and steps for the trusted scope, including idempotency keys. Returns `{"deleted": count}`. Clear external caches separately. Expiration and invalidation suppress use, not physical storage; plan retention and reset before reusing identities.

## Routing and integration

`retrieve(db, scope, payload, retrievers)` replaces `rankings` with a trusted mapping of channel names to synchronous callables `(scope, query, quota, absolute_monotonic_deadline) -> iterable of refs`. Wrap real lexical, semantic, temporal or other indexes. Only selected providers run, highest weight first (name breaks ties). The total candidate budget is divided evenly, remainder first; duplicates and invalid rows consume quota. Weighted reciprocal rank fusion adds `weight / (20 + one_based_rank)` once per ref per list; ties sort by ID. Already computed lists cannot save upstream work. The deadline is cooperative: enforce it inside providers, including I/O. Late rows are discarded; on provider timeout earlier evidence survives and remaining routes can run while time remains. Other exceptions propagate.

The English keyword classifier prefers temporal cues (e.g. “latest”), then semantic cues (“why”, “similar”), otherwise lexical. The matching channel starts at 1.25, others at 1. Votes persist across sessions in the same scope. Replay the latest 512 non-undone votes per class, ignoring unavailable revisions, adding ±0.5 with a seven-day half-life, then clamp to [0.25, 2]. This is a heuristic, not an encoder or a relevance guarantee.

`warm(db, scope, prefetch_payload, cache)` uses the same predictions as `prefetch` and calls `cache(scope, session, ref, ttl_seconds)` for each, returning the refs. TTL ends when enough supporting observations expire to drop below threshold. Count callback time against that TTL. Partition by scope, session and revision; invalidate on revocation, forget and session end. Callback errors propagate and cache side effects are not transactional. Never execute cached text.
