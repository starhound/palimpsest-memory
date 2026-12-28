"""Disposable Linux OpenSearch acceptance: two private nodes, synthetic data only."""
import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CLUSTER = 'palimpsest-authority-contract-test'
REPO = Path(__file__).resolve().parents[1]
HTTP_PORT = 19273


def request(host, route='', body=None, method=None):
    url = f'http://{host}:{HTTP_PORT}/{route}'
    req = urllib.request.Request(url, headers={'Content-Type': 'application/json'},
                                 data=json.dumps(body).encode() if body is not None else None,
                                 method=method)
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5) as reply:
        return json.load(reply)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=40)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('opensearch', type=Path, help='verified disposable OpenSearch 3.9.0 distribution')
    parser.add_argument('--authority-tests', action='store_true')
    args = parser.parse_args()
    binary = args.opensearch.resolve(strict=True) / 'bin/opensearch'
    global HTTP_PORT
    hosts = {'127.0.0.1':'disposable-contract-node', '127.0.0.2':'disposable-restore-node'}
    selected = None
    HTTP_PORT = 19273
    for transport_first in range(19373, 20373):
        transport_second = transport_first + 1
        ports = ((HTTP_PORT, transport_first), (HTTP_PORT, transport_second))
        sockets = []
        try:
            for host, pair in zip(hosts, ports, strict=True):
                for port in pair:
                    sock = socket.socket()
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sockets.append(sock)
                    sock.bind((host, port))
            selected = (HTTP_PORT, transport_first, transport_second)
            break
        except OSError:
            pass
        finally:
            for sock in sockets:
                sock.close()
    if selected is None:
        raise RuntimeError('no free private loopback HTTP/transport port set (HTTP 19273 is required by restore fixture)')
    HTTP_PORT, transport_first, transport_second = selected
    transport_ports = (transport_first, transport_second)
    with tempfile.TemporaryDirectory(prefix='palimpsest-drill-') as tmp:
        folder = Path(tmp).resolve()
        env = {'HOME':str(folder), 'PATH':os.environ['PATH'], 'LANG':'C.UTF-8', 'TMPDIR':str(folder),
               'OPENSEARCH_JAVA_OPTS':'-Xms512m -Xmx512m -XX:ActiveProcessorCount=3'}
        nodes = {}

        def start(host):
            local = folder/host
            for sub in ['tmp','data','logs','repo']:
                (local/sub).mkdir(mode=0o700, parents=True, exist_ok=True)
            log = local/'server.log'
            with log.open('ab') as output:
                nodes[host] = subprocess.Popen([str(binary), f'-Ecluster.name={CLUSTER}',
                    f'-Enode.name={hosts[host]}', f'-Enetwork.host={host}', f'-Ehttp.port={HTTP_PORT}',
                    f'-Etransport.port={transport_ports[0 if host == first else 1]}', '-Ediscovery.type=single-node', '-Eplugins.security.disabled=true',

                    *[f'-Epath.{key}={local/key}' for key in ('data','logs','repo')]],
                    env=dict(env, OPENSEARCH_TMPDIR=str(local/'tmp')), stdout=output, stderr=subprocess.STDOUT)
            for _ in range(90):
                if nodes[host].poll() is not None:
                    break
                try:
                    info = request(host)
                    if (info['name'] != hosts[host] or info['cluster_name'] != CLUSTER or
                            info['version']['distribution'] != 'opensearch' or info['version']['number'] != '3.9.0'):
                        raise RuntimeError('wrong node identity or OpenSearch version')
                    local_nodes = request(host, '_nodes/_local/process')['nodes']
                    if ([node['process']['id'] for node in local_nodes.values()] != [nodes[host].pid]
                            or nodes[host].poll() is not None):
                        raise RuntimeError('listener is not the owned JVM')
                    if info['cluster_uuid'] not in ('', '_na_') and request(host, '_cluster/health')['status'] != 'red':
                        return info['cluster_uuid']
                except OSError:
                    pass
                time.sleep(1)
            raise RuntimeError(log.read_text(errors='replace')[-5000:])

        try:
            first, second = hosts
            identity = start(first)
            index = 'palimpsest-restart-' + uuid.uuid4().hex
            doc = {'marker': uuid.uuid4().hex}
            request(first, index + '/_doc/1?refresh=wait_for', doc)
            request(first, index + '/_settings', {'index': {'blocks': {'write': True}}}, method='PUT')
            try:
                request(first, index + '/_doc/fenced-write?refresh=wait_for', {'marker': 'must-not-land'})
            except urllib.error.HTTPError as exc:
                payload = json.loads(exc.read())
                if (exc.code != 403 or payload.get('error', {}).get('type') != 'cluster_block_exception'):
                    raise RuntimeError(f'writer fence was not a cluster_block_exception: {exc.code} {payload}') from exc
            else:
                raise RuntimeError('fenced write unexpectedly succeeded')
            try:
                request(first, index + '/_doc/fenced-write')
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise RuntimeError(f'rejected fenced document was stored or unreadable: HTTP {exc.code}') from exc
            else:
                raise RuntimeError('rejected fenced document unexpectedly exists')
            if request(first, index + '/_doc/1')['_source'] != doc:
                raise RuntimeError('fenced write changed the acknowledged document')
            request(first, index + '/_settings', {'index': {'blocks': {'write': False}}}, method='PUT')
            print('Original writer fence: OpenSearch rejected write; acknowledged marker unchanged', flush=True)
            from palimpsest.native_search_backends import NativeOpenSearchVectorStore
            from palimpsest.opensearch_authority import OpenSearchAuthority

            from tests.test_opensearch_authority import Embeddings

            name = 'palimpsest-ack-' + uuid.uuid4().hex
            backend = NativeOpenSearchVectorStore(f'http://{first}:{HTTP_PORT}', name, 2, auth_mode='none')
            def authority():
                return OpenSearchAuthority(backend, Embeddings(), 'ack-test', 'isolated')

            store = authority()
            store.initialize()
            request(first, name + '/_settings', {'index': {'number_of_replicas': 0}}, method='PUT')
            def remember(key):
                return store.remember('Synthetic recorded ' + key, 'fixture', request_id=key)['id']

            keys = [f'ack-{i:03d}' for i in range(12)]
            with ThreadPoolExecutor(max_workers=4) as pool:
                receipts = dict(zip(keys, pool.map(remember, keys), strict=True))
            if len(set(receipts.values())) != len(keys):
                raise RuntimeError('non-unique acknowledgments')
            for restart_no in range(3):
                if restart_no == 0:
                    if request(first)['cluster_uuid'] != identity or nodes[first].poll() is not None:
                        raise RuntimeError('lost owned node')
                    nodes[first].kill()
                    nodes[first].wait(timeout=30)
                else:
                    stop(nodes[first])
                if identity != start(first) or request(first, index + '/_doc/1')['_source'] != doc:
                    raise RuntimeError(f'restart {restart_no + 1} did not preserve marker and cluster identity')
                store = authority()
                for key, ident in receipts.items():
                    if store.inspect(ident)['content'] != 'Synthetic recorded ' + key or remember(key) != ident:
                        raise RuntimeError('lost or replayed a different acknowledged write')
                wrong = OpenSearchAuthority(backend, Embeddings(), 'ack-test', 'other')
                try:
                    wrong.inspect(next(iter(receipts.values())))
                except ValueError:
                    pass
                else:
                    raise RuntimeError('foreign scope received an acknowledged record')
                if request(first, name + '/_count')['count'] != len(keys):
                    raise RuntimeError('receipt count mismatch after replay')
            print('12/12 acknowledged records survived JVM kill and two restarts; replay and scope passed', flush=True)
            if identity == start(second):
                raise RuntimeError('restore node not isolated')
            modules = ['tests.test_opensearch_snapshot_restore_live']
            if args.authority_tests:
                modules.append('tests.test_opensearch_authority_live')
            subprocess.run([sys.executable, '-m', 'unittest', '-v', *modules], cwd=REPO, check=True,
                           env=dict(env, PALIMPSEST_TEST_OPENSEARCH_PORT=str(HTTP_PORT),
                                    PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST=second,
                                    PALIMPSEST_TEST_OPENSEARCH_REPOSITORY=str(folder/second/'repo'),
                                    PALIMPSEST_REQUIRE_ISOLATED_RESTORE='1'))
        finally:
            for process in nodes.values():
                stop(process)


if __name__ == '__main__':
    main()
