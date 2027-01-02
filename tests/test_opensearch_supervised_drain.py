"""Real POSIX supervisor and HTTP transport, with synthetic and live native backends."""
import asyncio
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import PREFIX, OpenSearchAuthority

from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

ROOT = Path(__file__).resolve().parents[1]
READ = 'synthetic-drain-reader-' + 'r' * 32
WRITE = 'synthetic-drain-writer-' + 'w' * 32
LIVE_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')


def install_fixture():
    """Install the fake OpenSearch transport in the subprocess, not the lifecycle."""
    import logging
    import sqlite3

    # FastMCP otherwise selects Rich when installed and wraps stderr records.
    # Keep each audit and drain message intact for the exact assertions below.
    logging.basicConfig(level=logging.INFO, format='%(message)s', force=True)

    import uvicorn

    from adapters.mcp_http_admission import McpBodyAdmissionMiddleware

    root = Path(os.environ['SYNTHETIC_DRAIN_ROOT'])
    mode = os.environ['SYNTHETIC_DRAIN_MODE']

    def reject_sqlite(*args, **kwargs):
        (root / 'unexpected-sqlite').touch()
        raise AssertionError('OpenSearch must not open SQLite')

    sqlite3.connect = reject_sqlite

    def wait_for_release():
        while not (root / 'release').exists():
            time.sleep(0.01)

    live_index = os.environ.get('SYNTHETIC_DRAIN_LIVE_INDEX')

    def observe_create(handle, method, path, body=None, **kwargs):
        create = method == 'PUT' and path.startswith('/_create/')
        if create:
            with (root / 'create-attempts').open('a', encoding='utf-8') as attempts:
                attempts.write(path + '\n')
        result = handle(method, path, body, **kwargs)
        if create:
            # Withhold the confirmed result from the authority until the test releases it.
            with (root / 'commits.jsonl').open('a', encoding='utf-8') as ledger:
                ledger.write(json.dumps({'_id': result['_id'], '_source': body}) + '\n')
                ledger.flush()
                os.fsync(ledger.fileno())
            (root / 'write-committed').touch()
            wait_for_release()
        return result

    @classmethod
    def from_environment(cls, environ, namespace, workspace):
        (root / 'server-pid').write_text(str(os.getpid()), encoding='utf-8')
        backend = (NativeOpenSearchVectorStore('http://127.0.0.1:19273', live_index, 2, auth_mode='none')
                   if live_index else OpenSearchFixture())
        if live_index:
            identity = backend._request('GET', '/', root=True)
            if (identity['cluster_name'], identity['name'], identity['cluster_uuid']) != (
                'palimpsest-authority-contract-test', 'disposable-contract-node',
                os.environ['SYNTHETIC_DRAIN_LIVE_UUID'],
            ):
                raise RuntimeError('unexpected test cluster')
        backend._request = partial(observe_create, backend._request)
        store = cls(backend, Embeddings(), namespace, workspace)
        if live_index:
            store.verify()
        else:
            store.initialize()
        return store

    patch.object(OpenSearchAuthority, 'from_environment', from_environment).start()
    original_shutdown = uvicorn.Server.shutdown
    original_body = McpBodyAdmissionMiddleware.__call__

    async def shutdown(server, sockets=None):
        if mode == 'grace':
            # Enlarge only the observation window between real signal handling
            # and real listener closure, so the HTTP 503 can be tested on wire.
            (root / 'shutdown-entered').touch()
            while not (root / 'close-listener').exists():
                await asyncio.sleep(0.01)
        await original_shutdown(server, sockets=sockets)

    async def body(middleware, scope, receive, send):
        if (b'x-synthetic-partial', b'1') in scope.get('headers', []):
            (root / 'partial-admitted').touch()
        await original_body(middleware, scope, receive, send)

    patch.object(uvicorn.Server, 'shutdown', shutdown).start()
    patch.object(McpBodyAdmissionMiddleware, '__call__', body).start()


@unittest.skipUnless(os.name == 'posix', 'requires POSIX process groups')
class OpenSearchSupervisedDrainTests(unittest.TestCase):
    def _start(self, mode, drain_ms, shutdown_ms, *, live=None, exact_revision_metadata=False):
        temporary = tempfile.TemporaryDirectory(prefix='authority-drain-', dir=ROOT)
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / 'sitecustomize.py').write_text(
            'from tests.test_opensearch_supervised_drain import install_fixture\n'
            'install_fixture()\n', encoding='utf-8')
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        env = {
            'HOME': str(root), 'TMPDIR': str(root), 'PYTHONDONTWRITEBYTECODE': '1',
            'PYTHONPATH': os.pathsep.join((str(root), str(ROOT))),
            PREFIX + 'READ_TOKEN': READ, PREFIX + 'WRITE_TOKEN': WRITE,
            'SYNTHETIC_DRAIN_ROOT': str(root), 'SYNTHETIC_DRAIN_MODE': mode,
        }
        if live is not None:
            env.update(SYNTHETIC_DRAIN_LIVE_INDEX=live[0], SYNTHETIC_DRAIN_LIVE_UUID=live[1])
        self.process = subprocess.Popen([
            sys.executable, '-m', 'adapters.palimpsest_mcp_http',
            '--storage-backend', 'opensearch', '--host', '127.0.0.1', '--port', str(port),
            '--namespace', 'synthetic/drain', '--workspace', 'fixture',
            '--drain-on-exit', '--drain-timeout-ms', str(drain_ms),
            '--shutdown-timeout-ms', str(shutdown_ms),
            *(['--authority-exact-revision-metadata'] if exact_revision_metadata else []),
        ], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self._cleanup, self.process)
        self.root, self.port = root, port
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self._assert_running()
            try:
                status, result = self._post('memory_health', {}, token=READ)
                self.assertEqual(status, 200, result)
                self.assertEqual(self._tool_data(result)['memory_backend'], 'opensearch')
                return
            except OSError:
                time.sleep(0.02)
        self.fail('OpenSearch MCP did not become ready')

    @staticmethod
    def _cleanup(process):
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
        try:
            process.communicate(timeout=7)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=3)

    def _assert_running(self):
        if self.process.poll() is not None:
            _, stderr = self.process.communicate()
            self.fail(f'supervisor exited early: {stderr.decode(errors="replace")}')

    def _await_file(self, name):
        path = self.root / name
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self._assert_running()
            if path.exists():
                return path
            time.sleep(0.01)
        self.fail(f'timed out waiting for {name}')

    def _open_request(self, name, arguments, *, token=WRITE, partial=False):
        payload = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                              'params': {'name': name, 'arguments': arguments}}).encode()
        peer = socket.create_connection(('127.0.0.1', self.port), timeout=6)
        try:
            peer.sendall((f'POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n'
                          f'Authorization: Bearer {token}\r\n'
                          'Accept: application/json, text/event-stream\r\n'
                          'Content-Type: application/json\r\nConnection: close\r\n'
                          f'Content-Length: {len(payload)}\r\n'
                          + ('X-Synthetic-Partial: 1\r\n' if partial else '') + '\r\n').encode()
                         + (payload[:-1] if partial else payload))
        except BaseException:
            peer.close()
            raise
        return peer, payload[-1:]

    @staticmethod
    def _response(peer) -> tuple[int, Any]:
        with http.client.HTTPResponse(peer) as response:
            response.begin()
            body = response.read()
            return response.status, json.loads(body) if response.headers.get_content_type() == 'application/json' else body

    def _tool_data(self, response):
        result = response['result']
        self.assertFalse(result.get('isError'), result)
        return result.get('structuredContent') or json.loads(result['content'][0]['text'])

    def _post(self, name, arguments, *, token=WRITE):
        peer, _ = self._open_request(name, arguments, token=token)
        with peer:
            return self._response(peer)

    def _remember(self):
        return self._post('memory_remember', self._write_args('admitted'))

    @staticmethod
    def _write_args(request_id):
        return {'content': 'Synthetic Orchid drain fixture', 'source': 'process-test',
                'request_id': request_id}

    def _assert_exit(self, pid, *, forced):
        stdout, stderr = self.process.communicate(timeout=6)
        self.assertEqual(self.process.returncode, 0, stderr.decode(errors='replace'))
        if forced:
            self.assertIn(b'total shutdown deadline forced server process-group termination', stderr)
            self.assertIn(b'active mutation outcomes may be unknown; no retries were attempted', stderr)
            self.assertIn(b'MCP drain deadline reached; active outcomes remain unknown', stderr)
        else:
            self.assertNotIn(b'forced server process-group termination', stderr)
            self.assertNotIn(b'active outcomes remain unknown', stderr)
        for token in (READ, WRITE):
            self.assertNotIn(token.encode(), stdout + stderr)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        with self.assertRaises(ProcessLookupError):
            os.killpg(pid, 0)
        self.assertFalse((self.root / 'unexpected-sqlite').exists())
        commits = [json.loads(line) for line in (self.root / 'commits.jsonl').read_text().splitlines()]
        self.assertEqual(len(commits), 1)
        self.assertEqual(len((self.root / 'create-attempts').read_text().splitlines()), 1)
        self.assertEqual(commits[0]['_source']['content'], self._write_args('admitted')['content'])
        return stderr

    def test_cli_exact_revision_option_reaches_the_served_native_app(self):
        self._start('exact-revision', drain_ms=1500, shutdown_ms=5000, exact_revision_metadata=True)
        (self.root / 'release').touch()
        status, result = self._post('memory_remember', self._write_args('exact-revision'))
        self.assertEqual(status, 200)
        record = self._tool_data(result)
        status, result = self._post('memory_select_retained_revision',
                                    {'id': record['id'], 'revision': record['revision']}, token=READ)
        self.assertEqual(status, 200)
        selected = self._tool_data(result)
        self.assertEqual((selected['id'], selected['revision']), (record['id'], 1))
        self.assertNotIn('content', selected)

    def test_sigterm_fences_new_http_and_undispatched_tools_but_drains_an_active_write(self):
        self._start('grace', drain_ms=1500, shutdown_ms=5000)
        with ThreadPoolExecutor(max_workers=1) as clients:
            write = clients.submit(self._remember)
            self._await_file('write-committed')
            pid = int(self._await_file('server-pid').read_text())
            peer, last_byte = self._open_request('memory_remember', self._write_args('partial'), partial=True)
            with peer:
                self._await_file('partial-admitted')
                self.process.send_signal(signal.SIGTERM)
                self._await_file('shutdown-entered')
                status, refused = self._post('memory_remember', self._write_args('post-signal'))
                self.assertEqual(status, 503, refused)
                self.assertEqual(refused['error']['code'], 'shutting_down')
                peer.sendall(last_byte)
                status, refused = self._response(peer)
                self.assertEqual(status, 200, refused)
                self.assertTrue(refused['result']['isError'], refused)
                self.assertIn('no tool invocation', refused['result']['content'][0]['text'])
            (self.root / 'close-listener').touch()
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(('127.0.0.1', self.port), timeout=0.1):
                        time.sleep(0.01)
                except ConnectionRefusedError:
                    break
            else:
                self.fail('listener did not close during shutdown')
            self.assertFalse(write.done(), 'write replied before synthetic acknowledgement')
            (self.root / 'release').touch()
            status, result = write.result(timeout=4)
            self.assertEqual(status, 200, result)
            self.assertEqual(self._tool_data(result)['revision'], 1)
        stderr = self._assert_exit(pid, forced=False)
        self.assertEqual(stderr.count(b'"phase": "confirmed"'), 1)

    def test_total_deadline_reaps_committed_write_without_acknowledgement_or_retry(self):
        self._check_total_deadline()

    def _check_total_deadline(self, *, live=None):
        self._start('forced', drain_ms=150, shutdown_ms=1600, live=live)
        with ThreadPoolExecutor(max_workers=1) as clients:
            write = clients.submit(self._remember)
            self._await_file('write-committed')
            pid = int(self._await_file('server-pid').read_text())
            started = time.monotonic()
            self.process.send_signal(signal.SIGTERM)
            stderr = self._assert_exit(pid, forced=True)
            self.assertLess(time.monotonic() - started, 4)
            self.assertNotIn(b'"phase": "confirmed"', stderr)
            try:
                status, body = write.result(timeout=2)
            except (OSError, http.client.HTTPException):
                pass  # Connections may close before an HTTP error can be sent.
            else:
                self.assertNotEqual(status, 200, body)

    @unittest.skipUnless(LIVE_PORT, 'requires the disposable live OpenSearch node')
    def test_live_forced_shutdown_leaves_exactly_one_reconcilable_write(self):
        self.assertEqual(LIVE_PORT, '19273')
        index = 'palimpsest-drain-live-' + uuid4().hex
        backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', index, 2, auth_mode='none')
        identity = backend._request('GET', '/', root=True)
        self.assertEqual((identity['cluster_name'], identity['name'], identity['version']['distribution']),
                         ('palimpsest-authority-contract-test', 'disposable-contract-node', 'opensearch'))
        self.assertTrue(identity['cluster_uuid'] and identity['cluster_uuid'] != '_na_')
        self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)
        authority = OpenSearchAuthority(backend, Embeddings(), 'synthetic/drain', 'fixture')

        def cleanup():
            self.assertEqual(backend._request('GET', '/', root=True)['cluster_uuid'], identity['cluster_uuid'])
            backend._request('DELETE', '', allow_not_found=True)
            self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)

        self.addCleanup(cleanup)
        settings = {'index': {'knn': True, 'knn.derived_source.enabled': False, 'number_of_replicas': 0}}
        self.assertTrue(backend._request('PUT', '', {'settings': settings, 'mappings': authority._mapping()})['acknowledged'])
        self._check_total_deadline(live=(index, identity['cluster_uuid']))
        ledger = json.loads((self.root / 'commits.jsonl').read_text())
        row = authority.inspect(ledger['_id'])
        self.assertEqual((row['content'], row['revision']), (self._write_args('admitted')['content'], 1))
        # The ledger is an independent oracle, never an input to the retry.
        ident = ledger['_id']

        def snapshot():
            self.assertEqual(backend._request('GET', '/', root=True)['cluster_uuid'], identity['cluster_uuid'])
            doc = backend._request('GET', '/_doc/' + ident)
            self.assertIs(doc['found'], True)
            self.assertEqual((doc['_index'], doc['_id']), (index, ident))
            return doc['_seq_no'], doc['_primary_term'], doc['_source']

        before = snapshot()
        self._start('reconcile', drain_ms=1500, shutdown_ms=5000, live=(index, identity['cluster_uuid']))
        # An unexpected second create must fail the test, not hang the client.
        (self.root / 'release').touch()
        conflict = dict(self._write_args('admitted'), content='Synthetic conflicting payload')
        status, response = self._post('memory_remember', conflict)
        self.assertEqual(status, 200)
        self.assertIs(response['result']['isError'], True)
        self.assertEqual(snapshot(), before)

        status, response = self._remember()
        self.assertEqual(status, 200)
        recovered = self._tool_data(response)
        self.assertEqual((recovered['id'], recovered['revision'], recovered['content']),
                         (ident, 1, row['content']))
        self.assertEqual(snapshot(), before)
        status, response = self._post('memory_inspect', {'id': ident}, token=READ)
        self.assertEqual(status, 200)
        inspected = self._tool_data(response)
        self.assertEqual((inspected['id'], inspected['revision'], inspected['content']),
                         (ident, 1, row['content']))
        self.process.terminate()
        self.process.communicate(timeout=8)
        self.assertEqual(self.process.returncode, 0)
        for marker in ('unexpected-sqlite', 'create-attempts', 'commits.jsonl'):
            self.assertFalse((self.root / marker).exists(), marker)
        self.assertEqual(snapshot(), before)
        self.assertEqual(backend._request('GET', '/_count')['count'], 1)
