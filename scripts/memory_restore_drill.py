"""Disposable Linux OpenSearch acceptance: two private nodes, synthetic data only."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid


CLUSTER = 'palimpsest-authority-contract-test'
REPO = Path(__file__).resolve().parents[1]


def request(host, route='', body=None):
    url = f'http://{host}:19273/{route}'
    req = urllib.request.Request(url, headers={'Content-Type': 'application/json'},
                                 data=json.dumps(body).encode() if body else None)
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
    hosts = {'127.0.0.1':'disposable-contract-node', '127.0.0.2':'disposable-restore-node'}
    for host in hosts:
        for port in (19273, 19373):
            with socket.socket() as sock:
                sock.bind((host, port))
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
                    f'-Enode.name={hosts[host]}', f'-Enetwork.host={host}', '-Ehttp.port=19273',
                    '-Etransport.port=19373', '-Ediscovery.type=single-node', '-Eplugins.security.disabled=true',

                    *[f'-Epath.{key}={local/key}' for key in ('data','logs','repo')]],
                    env=dict(env, OPENSEARCH_TMPDIR=str(local/'tmp')), stdout=output, stderr=subprocess.STDOUT)
            for _ in range(90):
                if nodes[host].poll() is not None:
                    break
                try:
                    info = request(host)
                    if info['name'] != hosts[host] or info['cluster_name'] != CLUSTER:
                        raise RuntimeError('wrong node')
                    if request(host, '_cluster/health')['status'] != 'red':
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
            stop(nodes[first])
            if identity != start(first) or request(first, index + '/_doc/1')['_source'] != doc:
                raise RuntimeError('restart did not preserve marker')
            print('OpenSearch restart: synthetic document and cluster identity preserved', flush=True)
            if identity == start(second):
                raise RuntimeError('restore node not isolated')
            modules = ['tests.test_opensearch_snapshot_restore_live']
            if args.authority_tests:
                modules.append('tests.test_opensearch_authority_live')
            subprocess.run([sys.executable, '-m', 'unittest', '-v', *modules], cwd=REPO, check=True,
                           env=dict(env, PALIMPSEST_TEST_OPENSEARCH_PORT='19273',
                                    PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST=second,
                                    PALIMPSEST_TEST_OPENSEARCH_REPOSITORY=str(folder/second/'repo'),
                                    PALIMPSEST_REQUIRE_ISOLATED_RESTORE='1'))
        finally:
            for process in nodes.values():
                stop(process)


if __name__ == '__main__':
    main()
