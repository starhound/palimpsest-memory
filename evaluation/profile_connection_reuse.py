"""Bounded before/after profile of the actual MCP dispatch path on an isolated snapshot.

Usage: profile_hot.py SNAPSHOT MODE OUT.json   (MODE: profile | time)
Prints timings/hashes only; never result content.
"""
import cProfile, hashlib, io, json, os, pstats, statistics, sys, time
from pathlib import Path

sys.path.insert(0, os.getcwd())
for key in list(os.environ):
    if key.startswith(('PALIMPSEST_', 'REMOTE_GPU_', 'LANGFUSE_')):
        del os.environ[key]
os.environ.update(PALIMPSEST_EMBEDDING_ENABLED='0', PALIMPSEST_LANGFUSE_ENABLED='0', LANGFUSE_ENABLED='0')

from types import SimpleNamespace
from palimpsest.store import Store
from palimpsest.service import Service

SNAP, MODE, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
QUERIES = ('Casey', 'Palimpsest', 'Umbra', 'quantum banana telescope')
REPEATS = int(os.environ.get('PERF_REPEATS', '3'))

t = time.perf_counter()
store = Store(SNAP, namespace='cloud-hermes/default', workspace='global')
service = Service(store, require_principal=True, tracer=SimpleNamespace(enabled=False))
startup_ms = (time.perf_counter() - t) * 1000
# Isolated snapshot only: provision a throwaway agent credential for this process.
cred = service.security.provision(f'perf-probe-{os.getpid()}', 'isolated-snapshot', 'global', role='agent')
token = cred['token'] if isinstance(cred, dict) else cred
principal = service.security.authenticate(token, workspace='global')

def call(query):
    # Same calls the HTTP adapter makes per request (authenticate + authorize + dispatch).
    p = service.security.authenticate(token, workspace='global')
    service.security.authorize(p, 'read', 'global')
    return service.dispatch('search_hybrid', {'query': query, 'limit': 5, 'prefetch': False}, principal=p)

rows = []
for repeat in range(REPEATS):
    for q in QUERIES:
        wall, cpu = time.perf_counter(), time.process_time()
        err = None
        try:
            result = call(q)
        except Exception as exc:
            err, result = type(exc).__name__, None
        cpu_ms = (time.process_time() - cpu) * 1000
        wall_ms = (time.perf_counter() - wall) * 1000
        digest = hashlib.sha256(json.dumps(result, sort_keys=True, default=str).encode()).hexdigest() if result is not None else None
        rows.append(dict(repeat=repeat, query=q, wall_ms=round(wall_ms, 3), cpu_ms=round(cpu_ms, 3),
                         results=len(result['results']) if result else None, status=result.get('retrieval_status') if result else None,
                         output_sha256=digest, error=err))
walls = sorted(r['wall_ms'] for r in rows)
summary = dict(mode=MODE, startup_ms=round(startup_ms, 1), samples=len(rows), errors=sum(1 for r in rows if r['error']),
               cold_p50_ms=statistics.median(r['wall_ms'] for r in rows if r['repeat'] == 0),
               warm_p50_ms=statistics.median(r['wall_ms'] for r in rows if r['repeat'] > 0) if REPEATS > 1 else None,
               p50_ms=statistics.median(walls), p95_ms=walls[max(0, int(round(0.95 * len(walls))) - 1)], max_ms=walls[-1], rows=rows)
if MODE == 'profile':
    prof = cProfile.Profile()
    prof.enable()
    for q in QUERIES:
        call(q)
    prof.disable()
    s = io.StringIO()
    ps = pstats.Stats(prof, stream=s).sort_stats('cumulative')
    ps.print_stats(45)
    s2 = io.StringIO()
    pstats.Stats(prof, stream=s2).sort_stats('tottime').print_stats(30)
    summary['profile_cumulative'] = s.getvalue()
    summary['profile_tottime'] = s2.getvalue()
Path(OUT).write_text(json.dumps(summary, indent=1))
print(json.dumps({k: v for k, v in summary.items() if k not in ('rows', 'profile_cumulative', 'profile_tottime')}))
if MODE == 'profile':
    print(summary['profile_cumulative'][:9000])
    print(summary['profile_tottime'][:5000])
