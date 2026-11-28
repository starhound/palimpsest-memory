"""Isolated MCP HTTP loopback benchmark (not the live server). Prints timings/hashes only.

Usage: loopback_bench.py SNAPSHOT PORT LABEL OUT.json
Starts adapters/palimpsest_mcp_http.py on the snapshot, provisions a throwaway
credential inside the isolated snapshot, runs the same query mix through the
real MCP client, then stops the server.
"""
import asyncio, hashlib, json, os, signal, statistics, subprocess, sys, time, urllib.request
from pathlib import Path

sys.path.insert(0, os.getcwd())
for key in list(os.environ):
    if key.startswith(('PALIMPSEST_', 'REMOTE_GPU_', 'LANGFUSE_')):
        del os.environ[key]
os.environ.update(PALIMPSEST_EMBEDDING_ENABLED='0', PALIMPSEST_LANGFUSE_ENABLED='0', LANGFUSE_ENABLED='0')

SNAP, PORT, LABEL, OUT = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
QUERIES = ('Casey', 'Palimpsest', 'Umbra', 'quantum banana telescope')
REPEATS = int(os.environ.get('PERF_REPEATS', '3'))

from types import SimpleNamespace
from palimpsest.store import Store
from palimpsest.service import Service
store = Store(SNAP, namespace='cloud-hermes/default', workspace='global')
service = Service(store, require_principal=True, tracer=SimpleNamespace(enabled=False))
cred = service.security.provision(f'perf-loopback-{os.getpid()}', 'isolated-snapshot', 'global', role='agent')
token = cred['token'] if isinstance(cred, dict) else cred
del service, store

proc = subprocess.Popen([sys.executable, 'adapters/palimpsest_mcp_http.py', '--db', SNAP,
                         '--namespace', 'cloud-hermes/default', '--workspace', 'global',
                         '--host', '127.0.0.1', '--port', str(PORT)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
t0 = time.perf_counter()
for _ in range(200):
    try:
        urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{PORT}/mcp', method='GET'), timeout=1)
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
    async with streamablehttp_client(f'http://127.0.0.1:{PORT}/mcp', headers={'Authorization': 'Bearer ' + token}) as (r, w, _):
        async with ClientSession(r, w) as session:
            t = time.perf_counter()
            await session.initialize()
            init_ms = (time.perf_counter() - t) * 1000
            for repeat in range(REPEATS):
                for q in QUERIES:
                    t = time.perf_counter()
                    err = None
                    try:
                        res = await session.call_tool('memory_search_hybrid', {'query': q, 'limit': 5})
                        payload = json.loads(res.content[0].text) if res.content else None
                        if res.isError:
                            err = 'tool_error'
                    except Exception as exc:
                        err, payload = type(exc).__name__, None
                    ms = (time.perf_counter() - t) * 1000
                    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest() if payload is not None and not err else None
                    rows.append(dict(repeat=repeat, query=q, ms=round(ms, 3), results=len(payload.get('results', [])) if isinstance(payload, dict) else None,
                                     output_sha256=digest, error=err))
    return init_ms, rows

try:
    init_ms, rows = asyncio.run(run())
finally:
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()
ms = sorted(r['ms'] for r in rows)
summary = dict(label=LABEL, transport='mcp-streamable-http-loopback-isolated', server_ready_ms=round(server_ready_ms, 1),
               initialize_ms=round(init_ms, 1), samples=len(rows), errors=sum(1 for r in rows if r['error']),
               cold_p50_ms=statistics.median(r['ms'] for r in rows if r['repeat'] == 0),
               warm_p50_ms=statistics.median(r['ms'] for r in rows if r['repeat'] > 0) if REPEATS > 1 else None,
               p50_ms=statistics.median(ms), p95_ms=ms[max(0, int(round(0.95 * len(ms))) - 1)], max_ms=ms[-1], rows=rows)
Path(OUT).write_text(json.dumps(summary, indent=1))
print(json.dumps({k: v for k, v in summary.items() if k != 'rows'}))
