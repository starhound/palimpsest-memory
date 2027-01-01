"""Matched fixture provisioning and real OpenSearch-backed MCP selection; disposable only."""
import argparse
import json
import statistics
import time
import tracemalloc
import uuid
from contextlib import contextmanager
from email.message import Message
from http.client import HTTPConnection
from io import BytesIO
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.response import addinfourl

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.cognition import Authority, revalidate_selection
from palimpsest.domains.opensearch.authority import _digest
from scripts.benchmark_cognition_scale import (
    TIERS,
    check_resource_gate,
    digest_fixture,
    headroom,
    make_fixture,
    percentile,
    summarize,
)
from tests.test_opensearch_authority import Embeddings

_TRACE_STAGES = ('candidate_discovery', 'candidate_validation', 'preflight', 'other')


def _rpc_stage(method):
    if method == 'memory_search_hybrid':
        return 'candidate_discovery'
    if method in {'memory_inspect', 'memory_select_retained_revision'}:
        return 'candidate_validation'
    if method in {'memory_health', 'tools/list'}:
        return 'preflight'
    return 'other'


def _rpc_latency(values):
    if not values:
        return {'total': 0.0, 'p50': None, 'p95': None, 'p99': None}
    return {'total': round(sum(values), 3),
            'p50': round(statistics.median(values), 3),
            'p95': round(percentile(values, .95), 3),
            'p99': round(percentile(values, .99), 3)}


def summarize_control_latencies(latencies_by_control):
    result = {}
    for name, values in sorted(latencies_by_control.items()):
        summary = _rpc_latency(values)
        result[name] = {'sample_count': len(values),
                        'latency_ms': {key: summary[key] for key in ('p50', 'p95', 'p99')}}
    return result


def _distribution(values):
    return {'request_count': len(values), 'latency_ms': _rpc_latency(values)}


def _backend_operation(path):
    route = path.partition('?')[0]
    if route in {'/_search', '/_msearch'}:
        return 'search'
    if route.startswith('/_doc/') or route == '/_mget':
        return 'source_read'
    if route in {'', '/', '/_mapping'}:
        return 'identity'
    return 'other'


class BridgeTrace:
    """Trace serial benchmark calls only; nested timings are not additive."""

    boundary = 'AuthorityClient JSON-RPC request through the benchmark MCP bridge'

    def __init__(self, *, clock_ns=time.perf_counter_ns):
        self._clock_ns = clock_ns
        self._phase = 'selection'
        self.events = []
        self._backend = []

    @contextmanager
    def measure(self, method):
        started = self._clock_ns()
        try:
            yield
        finally:
            elapsed_ms = max(0, self._clock_ns() - started) / 1e6
            self.events.append((self._phase, method, elapsed_ms))

    @contextmanager
    def backend_requests(self, backend):
        request = backend._request

        def measured(method, path, *args, **kwargs):
            operation = _backend_operation(path)
            started = self._clock_ns()
            try:
                return request(method, path, *args, **kwargs)
            finally:
                elapsed_ms = max(0, self._clock_ns() - started) / 1e6
                self._backend.append((self._phase, operation, elapsed_ms))

        with patch.object(backend, '_request', new=measured):
            yield

    @contextmanager
    def post_selection(self):
        self._phase = 'post_selection'
        try:
            yield
        finally:
            self._phase = 'selection'

    def clear(self):
        self.events.clear()
        self._backend.clear()

    @staticmethod
    def _summary(events):
        stages = {stage: _distribution([ms for _, method, ms in events if _rpc_stage(method) == stage])
                  for stage in _TRACE_STAGES}
        methods = {name: _distribution([ms for _, method, ms in events if method == name])
                   for name in sorted({method for _, method, _ in events})}
        return {'request_count': len(events), 'stages': stages, 'methods': methods}

    def report(self):
        phases = {}
        for phase in ('selection', 'post_selection'):
            phases[phase] = self._summary([event for event in self.events if event[0] == phase])
            phases[phase]['backend'] = {
                kind: _distribution([ms for p, operation, ms in self._backend if p == phase and operation == kind])
                for kind in ('search', 'source_read', 'identity', 'other')
            }
        return {'boundary': self.boundary, 'phases': phases, **self._summary(self.events)}


def fixture(size, seed=640064):
    return [dict(content=text, scope=scope, state=state) for text, scope, state in make_fixture(size, seed)]


def digest(rows):
    return digest_fixture([(row['content'], row['scope'], row['state']) for row in rows])


def verify_disposable(backend, expected_uuid=None):
    url = urlsplit(backend.base_url)
    if url.hostname != '127.0.0.1' or not url.port or backend.base_url != f'http://127.0.0.1:{url.port}':
        raise RuntimeError('requires numeric loopback endpoint')
    info = backend._request('GET', '/', root=True)
    if (not expected_uuid or expected_uuid == '_na_' or info.get('cluster_uuid') != expected_uuid
            or info.get('name') != 'disposable-scale64-node'
            or info.get('cluster_name') != 'palimpsest-authority-contract-test'
            or info['version']['distribution'] != 'opensearch' or info['version']['number'] != '3.9.0'):
        raise RuntimeError('wrong disposable node identity')


@contextmanager
def bridge(store, endpoint, *, trace=None, read_token=None, write_token=None):
    read = read_token or uuid.uuid4().hex
    write = write_token or uuid.uuid4().hex
    app = create_authority_app(store, AuthorityCredentials(read, write, store.workspace),
                               enable_exact_revision_metadata=True)
    source = Authority(endpoint, store.namespace, store.workspace, read, exact_bridge=True)

    def local(request, *, timeout):
        if trace is None:
            response = client.post(request.full_url, headers=dict(request.header_items()), content=request.data)
        else:
            payload = json.loads(request.data)
            params = payload.get('params', {})
            method = params.get('name') if isinstance(params, dict) else None
            method = method if isinstance(method, str) else payload.get('method', 'unknown')
            with trace.measure(method):
                response = client.post(request.full_url, headers=dict(request.header_items()), content=request.data)
        headers = Message()
        headers['Content-Type'] = response.headers['content-type']
        return addinfourl(BytesIO(response.content), headers, endpoint, response.status_code)

    with TestClient(app, base_url=endpoint, client=('127.0.0.1', 12346)) as client:
        with patch.object(source._client._opener, 'open', side_effect=local):
            yield source


def seed_rows(store, rows, cluster):
    backend = store.backend
    for start in range(0, len(rows), 500):
        verify_disposable(backend, cluster)
        batch = []
        for row in rows[start:start + 500]:
            text = row['content']
            doc = store._active(text, 'synthetic-benchmark', 'general', 1,
                                _digest(text, 'synthetic-benchmark', 'general'))
            batch.extend((json.dumps({'create': {'_id': uuid.uuid4().hex}}), json.dumps(doc)))
        conn = HTTPConnection('127.0.0.1', urlsplit(backend.base_url).port, timeout=60)
        try:
            conn.request('POST', f'/{backend.index}/_bulk', ('\n'.join(batch) + '\n').encode(),
                         {'Content-Type': 'application/x-ndjson'})
            response = conn.getresponse()
            result = json.load(response)
            if (response.status != 200 or result.get('errors') is not False
                    or len(result['items']) != len(batch) // 2
                    or any(item['create']['status'] != 201 for item in result['items'])):
                raise RuntimeError('incomplete bulk fixture')
        finally:
            conn.close()


def run_tier(port, size, cluster, *, allow_large=False):
    ram, disk = headroom()
    check_resource_gate(size, available_bytes=ram, free_disk_bytes=disk, allow_large=allow_large)
    url = f'http://127.0.0.1:{port}'
    backend = NativeOpenSearchVectorStore(url, 'palimpsest-scale-' + uuid.uuid4().hex, 2, auth_mode='none')
    verify_disposable(backend, cluster)
    if size > 100_000:
        nodes = backend._request('GET', '/_nodes/_local/stats/fs', root=True)['nodes']
        if len(nodes) != 1:
            raise ValueError('cannot verify disposable node storage')
        paths = next(iter(nodes.values()))['fs']['data']
        free = min(path['available_in_bytes'] for path in paths)
        check_resource_gate(size, available_bytes=ram, free_disk_bytes=free, allow_large=allow_large)
    rows = fixture(size)
    second = NativeOpenSearchVectorStore(url, 'palimpsest-scale-' + uuid.uuid4().hex, 2, auth_mode='none')
    store = OpenSearchAuthority(backend, Embeddings(), 'bench', 'scope-a')
    other = OpenSearchAuthority(second, Embeddings(), 'bench', 'scope-b')
    settings = {'number_of_replicas': 0, 'knn': True, 'knn.derived_source.enabled': False}
    if backend._request('PUT', '', {'settings': {'index': settings}, 'mappings': store._mapping()}).get('acknowledged') is not True:
        raise RuntimeError('creation failed')
    created = [backend]
    try:
        verify_disposable(second, cluster)
        if second._request('PUT', '', {'settings': {'index': settings}, 'mappings': other._mapping()}).get('acknowledged') is not True:
            raise RuntimeError('control creation failed')
        created.append(second)
        store.verify()
        other.verify()
        begin = time.perf_counter()
        seed_rows(store, rows[:-3], cluster)
        cross = other.remember(rows[-3]['content'], 'synthetic-benchmark')['id']
        stale = store.remember(rows[-2]['content'], 'synthetic-benchmark')['id']
        store.correct(stale, 'current replacement text slate-harbor-4492', 'synthetic-benchmark', 1,
                      request_id='bench-correction')
        last = store.remember(rows[-1]['content'], 'synthetic-benchmark')['id']
        elapsed = time.perf_counter() - begin
        stats = backend._request('GET', '/_stats/store,docs')['indices'][backend.index]['primaries']
        control_stats = second._request('GET', '/_stats/store,docs')['indices'][second.index]['primaries']
        if backend._request('GET', '/_count')['count'] != size - 1 or second._request('GET', '/_count')['count'] != 1:
            raise RuntimeError('unexpected fixture size')
        with bridge(other, url + '/mcp') as control:
            if control.snapshot([cross])[1][0]['id'] != cross:
                raise RuntimeError('missing cross-scope positive control')
        trace = BridgeTrace()
        with bridge(store, url + '/mcp', trace=trace) as source, trace.backend_requests(backend):
            expected = {row['id']: row['revision'] for row in source.snapshot([last, stale])[1]}
            trace.clear()
            probes = [('beyond_prefix', 'cobalt-orbit-7391', last), ('absent', 'absent-answer-0000', None),
                      ('stale_revision', 'amber-archive-1824', None), ('superseding_revision', 'slate-harbor-4492', stale),
                      ('cross_scope', 'violet-bridge-2836', None)]
            latency, hits, controls, control_latency = [], [], {}, {}
            tracemalloc.start()
            for name, query, target in probes:
                control_latency[name] = []
                for _ in range(5):
                    started = time.perf_counter()
                    selection = source.select(query, {'max_ids': 32, 'max_bytes': 8192})
                    elapsed_ms = (time.perf_counter() - started) * 1000
                    latency.append(elapsed_ms)
                    control_latency[name].append(elapsed_ms)
                    refs = selection['refs']
                    ids = {ref['id']: ref['revision'] for ref in refs}
                    ok = (ids.get(target) == expected[target] if target else
                          (stale not in ids if name == 'stale_revision' else cross not in ids if name == 'cross_scope' else not ids))
                    # Empty selections carry no pins to revalidate. Require a complete negative.
                    with trace.post_selection():
                        current = (revalidate_selection(source, selection)['status'] == 'ok' if refs
                                   else selection['truncation'] == 'none')
                    hits.append(ok and cross not in ids and selection.get('status') != 'unavailable' and current)
                controls[name] = sum(hits[-5:])
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
        return dict(size=size, seed=640064, fixture_sha256=digest(rows), concurrency=1, controls=controls,
                    indexing_seconds=elapsed, fixture_rows_per_second=size / elapsed, python_peak_bytes=peak,
                    primary_bytes=stats['store']['size_in_bytes'] + control_stats['store']['size_in_bytes'],
                    matched_control_latency_ms=summarize_control_latencies(control_latency),
                    authority_rpc=trace.report(), **summarize(latency, hits))
    finally:
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        for owned in created:
            verify_disposable(owned, cluster)
            if owned._request('DELETE', '').get('acknowledged') is not True:
                raise RuntimeError('cleanup failed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--cluster-uuid', required=True)
    parser.add_argument('--size', type=int, choices=(*TIERS, 1_000_000), required=True)
    parser.add_argument('--allow-large', action='store_true')
    args = parser.parse_args()
    print(json.dumps(run_tier(args.port, args.size, args.cluster_uuid, allow_large=args.allow_large), sort_keys=True))
