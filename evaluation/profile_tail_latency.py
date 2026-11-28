"""Tail-latency profile of the production search_hybrid path on an isolated snapshot.

Historically this profiled the HMS reranker arm; HMS was retired in 0.6.0 and
the script now profiles the native deterministic(+vector) path only.  Setting
PALIMPSEST_MEMORY_BACKEND=hms is refused by the engine (RetiredIntegration), it
is not silently ignored.  The ``hms_status`` column is kept (always null) so
rows stay comparable with the historical reports under evaluation/reports.

Usage: profile_tail_latency.py SNAPSHOT MODE LABEL OUT.json
  MODE: seed | inprocess | loopback  (loopback starts adapters/palimpsest_mcp_http.py on a free port)
  seed: writes the 18 source-grounded semantic_matched_v2 facts (6 topics x 3 owners) and the 9
        conversational_corpus seed memories into the ISOLATED snapshot copy through the normal
        remember + provenance_repair path and records id -> label in
        SNAPSHOT.labels.json (labels only, never content). Seed one copy, then copy it per arm so ids and
        output hashes are comparable across arms. Later modes read the sidecar to report which seeded
        targets each query actually matched (positive coverage), without the fixture text.
Environment honoured: PERF_REPEATS (default 5; repeat 0 = cold in a fresh process), PERF_PORT (loopback).
Embeddings and telemetry are forced off. Prints timings/hashes/counts only; never result content.
Query mix: 4 stems (same as subsecond-* reports) plus the source-grounded evaluation cases from
evaluation/adversarial_v1.json, evaluation/semantic_matched_v2.json and evaluation/conversational_corpus.json
(8 held-out cases with expected_ids, including irrelevant/privacy negatives). Without seeding, those cases
abstain (their facts are not in the live corpus) and only exercise the no-candidate path; with seeding,
matched targets per query are reported per slice (lexical-exact / paraphrase / paraphrase-broad-packet).
"""
import hashlib, json, os, statistics, sys, time
from pathlib import Path

sys.path.insert(0, os.getcwd())
for key in list(os.environ):
    if key.startswith(('REMOTE_GPU_', 'LANGFUSE_')) or key in {'PALIMPSEST_EMBEDDING_ENABLED', 'PALIMPSEST_LANGFUSE_ENABLED', 'PALIMPSEST_VECTOR_DB'}:
        del os.environ[key]
os.environ.update(PALIMPSEST_EMBEDDING_ENABLED='0', PALIMPSEST_LANGFUSE_ENABLED='0', LANGFUSE_ENABLED='0')

SNAP, MODE, LABEL, OUT = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
REPEATS = int(os.environ.get('PERF_REPEATS', '5'))
STEMS = ('Casey', 'Palimpsest', 'Umbra', 'quantum banana telescope')
_adv = json.loads(Path('evaluation/adversarial_v1.json').read_text())['cases']
_corpus = json.loads(Path('evaluation/semantic_matched_v2.json').read_text())
_sem = _corpus['queries']
_conv = json.loads(Path('evaluation/conversational_corpus.json').read_text())
CASES = ([('adversarial_v1:' + c['id'], c['query']) for c in _adv] + [('semantic_matched_v2:' + q['id'], q['query']) for q in _sem]
         + [('conversational:' + c['id'], c['query']) for c in _conv['cases']])
QUERIES = [('stem:' + q, q) for q in STEMS] + CASES
SETS = {query_id: ('stem' if query_id.startswith('stem:') else 'case') for query_id, _ in QUERIES}
# Seeded queries: which seeded labels count as relevant (topic group / expected_ids); empty = negative control.
EXPECTED = {**{'semantic_matched_v2:' + q['id']: {q['topic'] + ':' + o for o in _corpus['owners']} for q in _sem},
            **{'conversational:' + c['id']: {'conv:' + i for i in c['expected_ids']} for c in _conv['cases']}}
SLICE = {**{'semantic_matched_v2:' + q['id']: 'semantic_matched_v2/' + q['slice'] for q in _sem},
         **{'conversational:' + c['id']: 'conversational/' + c['kind'] for c in _conv['cases']}}
LABELS_PATH = Path(SNAP + '.labels.json')
LABELS = json.loads(LABELS_PATH.read_text())['labels'] if LABELS_PATH.is_file() else {}  # memory id -> 'topic:owner'

CONFIG = {k: os.environ.get(k) for k in ('PALIMPSEST_MEMORY_BACKEND', 'PALIMPSEST_UPSTREAM_WORKER', 'PALIMPSEST_HMS_MODULE')}


def digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def coverage(query_id, result):
    """Seeded targets a query actually returned: labels only, never content or query text."""
    ids = [r.get('id') for r in (result or {}).get('results', [])] if isinstance(result, dict) else []
    matched = [LABELS[i] for i in ids if i in LABELS]
    return dict(matched_targets=matched, relevant_hits=sum(1 for m in matched if m in EXPECTED.get(query_id, ())))


def positive_coverage(rows):
    if not LABELS:
        return None
    out = {'seeded_targets': len(LABELS), 'positive_queries': 0, 'positive_queries_with_relevant_target': 0,
           'negative_queries': 0, 'negative_queries_clean': 0, 'by_slice': {}, 'hms_positive_signal_queries': 0,
           'matched_targets_by_query': {}, 'non_seeded_queries_matching_seeded_targets': []}
    seen = {}
    for r in rows:
        if r['query_id'] in EXPECTED:
            seen.setdefault(r['query_id'], []).append(r)
        elif r['matched_targets'] and r['query_id'] not in out['non_seeded_queries_matching_seeded_targets']:
            out['non_seeded_queries_matching_seeded_targets'].append(r['query_id'])
    for query_id, group in seen.items():
        positive = bool(EXPECTED[query_id])
        hit = all(g['relevant_hits'] > 0 for g in group)
        clean = all(not g['matched_targets'] for g in group)
        out['positive_queries' if positive else 'negative_queries'] += 1
        out['positive_queries_with_relevant_target' if positive else 'negative_queries_clean'] += hit if positive else clean
        sl = out['by_slice'].setdefault(SLICE[query_id], {'queries': 0, 'with_relevant_target': 0, 'clean': 0})
        sl['queries'] += 1; sl['with_relevant_target'] += hit; sl['clean'] += clean
        out['matched_targets_by_query'][query_id] = sorted({m for g in group for m in g['matched_targets']})
        out['hms_positive_signal_queries'] += all(g['retrieval_method'] == 'deterministic+hms-rerank' for g in group)
    return out


def seed():
    from types import SimpleNamespace
    from palimpsest.store import Store
    from palimpsest.service import Service
    if LABELS_PATH.exists():
        raise SystemExit('snapshot already seeded: ' + str(LABELS_PATH))
    store = Store(SNAP, namespace='cloud-hermes/default', workspace='global')
    service = Service(store, require_principal=True, tracer=SimpleNamespace(enabled=False))
    cred = service.security.provision(f'perf-seed-{os.getpid()}', 'isolated-snapshot', 'global', role='read-write')
    writer = service.security.authenticate(cred['token'] if isinstance(cred, dict) else cred, workspace='global')
    labels = {}
    for topic in _corpus['topics']:
        for owner in _corpus['owners']:
            row = service.dispatch('remember', {'content': _corpus['fact_template'].format(topic=topic, owner=owner),
                                                'source': 'evaluation:synthetic', 't_valid': '2026-01-01T00:00:00Z'}, principal=writer)
            repair = service.dispatch('provenance_repair', {'id': row['id'], 'user_confirmed': True, 'source_ref': 'evaluation:synthetic',
                                                            'source_hash': 'fixture-hash-v1'}, principal=writer)
            if not repair['repair_applied'] or repair['classification'] != 'verified':
                raise SystemExit('seed provenance repair incomplete')
            labels[row['id']] = topic + ':' + owner
    accepted = {'content', 'source', 'category', 't_valid', 'entities', 'visibility', 'memory_type', 'owner_agent', 'owner_deployment'}
    repaired = 0
    for memory in _conv['seed_memories']:
        row = service.dispatch('remember', {k: v for k, v in memory.items() if k in accepted}, principal=writer)
        repair = service.dispatch('provenance_repair', {'id': row['id'], 'user_confirmed': True, 'source_ref': memory['source'],
                                                        'source_hash': 'fixture-hash-v1'}, principal=writer)
        repaired += bool(repair['repair_applied'])  # private/untrusted seeds may stay unrepaired by policy; recorded, not forced
        labels[row['id']] = 'conv:' + memory['id']
    LABELS_PATH.write_text(json.dumps({'schema_version': _corpus['schema_version'], 'labels': labels}, indent=1))
    return dict(seeded_targets=len(labels), conversational_repaired=repaired, fixtures=[_corpus['schema_version'], 'conversational_corpus:' + str(_conv['version'])]), []


def summarize(rows, key='wall_ms'):
    def pct(values, p):
        values = sorted(values)
        return values[max(0, int(round(p * len(values))) - 1)] if values else None
    out = {}
    for group in ('stem', 'case', 'all'):
        sel = [r for r in rows if group == 'all' or r['set'] == group]
        walls = [r[key] for r in sel]
        out[group] = dict(samples=len(sel), errors=sum(1 for r in sel if r['error']),
                          cold_p50_ms=statistics.median(r[key] for r in sel if r['repeat'] == 0) if sel else None,
                          warm_p50_ms=statistics.median([r[key] for r in sel if r['repeat'] > 0] or [0]) if REPEATS > 1 else None,
                          p50_ms=statistics.median(walls) if walls else None, p95_ms=pct(walls, 0.95), max_ms=max(walls) if walls else None)
    return out


def hashes(rows):
    by = {}
    for r in rows:
        by.setdefault(r['query_id'], set()).add(r['output_sha256'])
    return {q: sorted(h - {None}) for q, h in by.items()}, all(len(h - {None}) <= 1 for h in by.values())


def inprocess():
    from types import SimpleNamespace
    from palimpsest.store import Store
    from palimpsest.service import Service
    t = time.perf_counter()
    store = Store(SNAP, namespace='cloud-hermes/default', workspace='global')
    service = Service(store, require_principal=True, tracer=SimpleNamespace(enabled=False))
    startup_ms = (time.perf_counter() - t) * 1000
    cred = service.security.provision(f'perf-probe-{os.getpid()}', 'isolated-snapshot', 'global', role='agent')
    token = cred['token'] if isinstance(cred, dict) else cred
    phase = {}
    def timed(name, fn):
        def wrapper(*a, **k):
            t = time.perf_counter()
            try:
                return fn(*a, **k)
            finally:
                phase[name] = phase.get(name, 0.0) + (time.perf_counter() - t) * 1000
        return wrapper
    store.search = timed('store_search_ms', store.search)
    rows = []
    for repeat in range(REPEATS):
        for query_id, q in QUERIES:
            phase.clear()
            err = result = None
            wall, cpu = time.perf_counter(), time.process_time()
            try:
                with store.read_session():  # same boundary as the HTTP adapter
                    p = service.security.authenticate(token, workspace='global')
                    service.security.authorize(p, 'read', 'global')
                    result = service.dispatch('search_hybrid', {'query': q, 'limit': 5, 'prefetch': False}, principal=p)
            except Exception as exc:
                err = type(exc).__name__
            cpu_ms = (time.process_time() - cpu) * 1000
            wall_ms = (time.perf_counter() - wall) * 1000
            first = result['results'][0] if result and result['results'] else {}
            rows.append(dict(repeat=repeat, set=SETS[query_id], query_id=query_id, wall_ms=round(wall_ms, 3), cpu_ms=round(cpu_ms, 3),
                             results=len(result['results']) if result else None, status=result.get('retrieval_status') if result else None,
                             retrieval_method=first.get('retrieval_method'), hms_status=first.get('hms_status'),
                             output_sha256=digest(result) if result is not None else None, error=err,
                             **coverage(query_id, result), **{k: round(v, 3) for k, v in phase.items()}))
    return dict(startup_ms=round(startup_ms, 1)), rows


def loopback():
    import asyncio, signal, socket, subprocess, urllib.request
    from types import SimpleNamespace
    from palimpsest.store import Store
    from palimpsest.service import Service
    store = Store(SNAP, namespace='cloud-hermes/default', workspace='global')
    service = Service(store, require_principal=True, tracer=SimpleNamespace(enabled=False))
    cred = service.security.provision(f'perf-loopback-{os.getpid()}', 'isolated-snapshot', 'global', role='agent')
    token = cred['token'] if isinstance(cred, dict) else cred
    del service, store
    port = int(os.environ.get('PERF_PORT') or 0)
    if not port:
        s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
    proc = subprocess.Popen([sys.executable, 'adapters/palimpsest_mcp_http.py', '--db', SNAP, '--namespace', 'cloud-hermes/default',
                             '--workspace', 'global', '--host', '127.0.0.1', '--port', str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.perf_counter()
    for _ in range(300):
        try:
            urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{port}/mcp', method='GET'), timeout=1)
            break
        except urllib.error.HTTPError:
            break
        except Exception:
            time.sleep(0.1)
    server_ready_ms = (time.perf_counter() - t0) * 1000
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async def run():
        rows = []
        async with streamablehttp_client(f'http://127.0.0.1:{port}/mcp', headers={'Authorization': 'Bearer ' + token}) as (r, w, _):
            async with ClientSession(r, w) as session:
                t = time.perf_counter()
                await session.initialize()
                init_ms = (time.perf_counter() - t) * 1000
                for repeat in range(REPEATS):
                    for query_id, q in QUERIES:
                        t = time.perf_counter()
                        err = payload = None
                        try:
                            res = await session.call_tool('memory_search_hybrid', {'query': q, 'limit': 5})
                            payload = json.loads(res.content[0].text) if res.content else None
                            if res.isError:
                                err = 'tool_error'
                        except Exception as exc:
                            err = type(exc).__name__
                        ms = (time.perf_counter() - t) * 1000
                        first = payload['results'][0] if isinstance(payload, dict) and payload.get('results') else {}
                        rows.append(dict(repeat=repeat, set=SETS[query_id], query_id=query_id, wall_ms=round(ms, 3),
                                         results=len(payload.get('results', [])) if isinstance(payload, dict) else None,
                                         retrieval_method=first.get('retrieval_method'), hms_status=first.get('hms_status'),
                                         output_sha256=digest(payload) if payload is not None and not err else None, error=err,
                                         **coverage(query_id, payload)))
        return init_ms, rows
    try:
        init_ms, rows = asyncio.run(run())
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
    return dict(server_ready_ms=round(server_ready_ms, 1), initialize_ms=round(init_ms, 1)), rows


extra, rows = {'seed': seed, 'inprocess': inprocess, 'loopback': loopback}[MODE]()
if MODE == 'seed':
    Path(OUT).write_text(json.dumps(dict(label=LABEL, mode=MODE, **extra), indent=1))
    print(json.dumps(dict(label=LABEL, mode=MODE, **extra)))
    raise SystemExit(0)
by_query, stable = hashes(rows)
summary = dict(label=LABEL, mode=MODE, config=CONFIG, repeats=REPEATS, queries=len(QUERIES), **extra,
               latency=summarize(rows), hashes_stable_across_repeats=stable, output_sha256=by_query,
               positive_coverage=positive_coverage(rows),
               results_per_query={q: sorted({r['results'] for r in rows if r['query_id'] == q}) for q, _ in QUERIES},
               rows=rows)
if MODE == 'inprocess':
    summary['phase_median_ms'] = {k: round(statistics.median(r.get(k, 0.0) for r in rows if r['set'] == 'stem'), 3) for k in ('store_search_ms', 'bridge_ms')}
    summary['phase_max_ms'] = {k: round(max(r.get(k, 0.0) for r in rows), 3) for k in ('store_search_ms', 'bridge_ms')}
Path(OUT).write_text(json.dumps(summary, indent=1))
print(json.dumps({k: v for k, v in summary.items() if k not in ('rows', 'output_sha256', 'results_per_query')}))
