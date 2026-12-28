"""Matched fixture provisioning and real OpenSearch-backed MCP selection; disposable only."""
import argparse
import json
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
    summarize,
)
from tests.test_opensearch_authority import Embeddings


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
def bridge(store, endpoint):
    read = uuid.uuid4().hex
    app = create_authority_app(store, AuthorityCredentials(read, uuid.uuid4().hex, store.workspace),
                               enable_exact_revision_metadata=True)
    source = Authority(endpoint, store.namespace, store.workspace, read, exact_bridge=True)

    def local(request, *, timeout):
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
        with bridge(store, url + '/mcp') as source:
            expected = {row['id']: row['revision'] for row in source.snapshot([last, stale])[1]}
            probes = [('beyond_prefix', 'cobalt-orbit-7391', last), ('absent', 'absent-answer-0000', None),
                      ('stale_revision', 'amber-archive-1824', None), ('superseding_revision', 'slate-harbor-4492', stale),
                      ('cross_scope', 'violet-bridge-2836', None)]
            latency, hits, controls = [], [], {}
            tracemalloc.start()
            for name, query, target in probes:
                for _ in range(5):
                    started = time.perf_counter()
                    selection = source.select(query, {'max_ids': 32, 'max_bytes': 8192})
                    latency.append((time.perf_counter() - started) * 1000)
                    refs = selection['refs']
                    ids = {ref['id']: ref['revision'] for ref in refs}
                    ok = (ids.get(target) == expected[target] if target else
                          (stale not in ids if name == 'stale_revision' else cross not in ids if name == 'cross_scope' else not ids))
                    # Empty selections carry no pins to revalidate. Require a complete negative.
                    current = (revalidate_selection(source, selection)['status'] == 'ok' if refs
                               else selection['truncation'] == 'none')
                    hits.append(ok and cross not in ids and selection.get('status') != 'unavailable' and current)
                controls[name] = sum(hits[-5:])
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
        return dict(size=size, seed=640064, fixture_sha256=digest(rows), concurrency=1, controls=controls,
                    indexing_seconds=elapsed, fixture_rows_per_second=size / elapsed, python_peak_bytes=peak,
                    primary_bytes=stats['store']['size_in_bytes'] + control_stats['store']['size_in_bytes'], **summarize(latency, hits))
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
