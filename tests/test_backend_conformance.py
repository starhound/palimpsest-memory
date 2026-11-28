"""Contract tests use disposable SQLite and fake gateways, not vendor services."""
import json
import math
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from palimpsest.vector_adapters import ADAPTERS
from palimpsest.vector_store import SQLiteVectorStore, available_backends


class Gateway(BaseHTTPRequestHandler):
    def do_POST(self):
        server = self.server
        server.calls.append((self.path, self.headers.get('Authorization')))
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        mode = server.mode
        if mode == 'slow':
            time.sleep(0.1)
        status = 200
        if self.headers.get('Authorization') != 'Bearer fixture-key':
            status, out = 401, {'error': 'unauthorized'}
        elif mode == 'error':
            status, out = 503, {'error': 'fixture failure'}
        elif mode == 'redirect':
            self.send_response(302)
            self.send_header('Location', server.base + '/redirect-target')
            self.end_headers()
            return
        elif mode == 'malformed':
            out = b'not JSON'
        elif mode == 'bad-ack':
            out = {'ok': False}
        elif mode == 'bad-match':
            out = {'matches': [{'id': 'x', 'score': 1, 'metadata': {'dimension': 3}}]}
        elif self.path.endswith('/upsert'):
            server.rows[body['key']] = (body['vector'], body['metadata'])
            out = {'ok': True}
        elif self.path.endswith('/delete'):
            server.rows.pop(body['key'], None)
            out = {'ok': True}
        else:
            q = body['vector']
            rows = [{'id': key, 'score': sum(a*b for a, b in zip(q, v)), 'metadata': m}
                    for key, (v, m) in server.rows.items() if len(v) == len(q)]
            out = {'matches': sorted(rows, key=lambda r: (-r['score'], r['id']))[:body['limit']]}
        raw = out if isinstance(out, bytes) else json.dumps(out).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, self.headers.get('Authorization')))
        raw = b'{"matches": []}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class BackendConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Gateway)
        cls.server.base = f'http://127.0.0.1:{cls.server.server_port}'
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.server.mode = 'normal'
        self.server.rows = {}
        self.server.calls = []

    def remote(self, name, **kwargs):
        return ADAPTERS[name](self.server.base, api_key='fixture-key', **kwargs)

    def test_inventory_and_common_behavior(self):
        self.assertEqual(set(ADAPTERS), set(available_backends()))
        for name in ADAPTERS:
            with self.subTest(backend=name):
                self.server.rows = {}
                backend = SQLiteVectorStore(':memory:') if name == 'sqlite3' else self.remote(name)
                try:
                    backend.upsert('a', [3, 0], {'dimension': 2, 'source': 'fixture'})
                    backend.upsert('b', [0, 2])
                    rows = backend.search([1, 0], 1)
                    self.assertEqual([r.key for r in rows], ['a'])
                    self.assertAlmostEqual(rows[0].score, 1)
                    self.assertEqual(rows[0].metadata['source'], 'fixture')
                    backend.upsert('a', [-1, 0], {'dimension': 2})
                    self.assertEqual([r.key for r in backend.search([1, 0])], ['b', 'a'])
                    backend.delete('b')
                    backend.delete('b')
                    self.assertEqual([r.key for r in backend.search([1, 0])], ['a'])
                    self.assertEqual(backend.search([1, 0], 0), [])
                    self.assertEqual(backend.search([1, 0, 0]), [])
                    for vector in ([], [0, 0], [math.nan, 1]):
                        with self.assertRaises(ValueError):
                            backend.upsert('invalid', vector)
                    with self.assertRaises(ValueError):
                        backend.upsert('invalid', [1, 0], {'dimension': 3})
                finally:
                    backend.close()

    def test_every_gateway_auth_errors_timeouts_and_dimension_mismatch(self):
        for name, adapter in ADAPTERS.items():
            if adapter is None:
                continue
            with self.subTest(backend=name):
                self.server.mode = 'normal'
                backend = self.remote(name, timeout=0.02)
                with self.assertRaises(RuntimeError):
                    adapter(self.server.base, api_key='wrong').search([1, 0])
                for mode in ('error', 'slow', 'malformed', 'redirect'):
                    self.server.mode = mode
                    before = len(self.server.calls)
                    with self.assertRaises(RuntimeError):
                        backend.search([1, 0])
                    self.assertEqual(len(self.server.calls), before + 1)
                self.server.mode = 'bad-ack'
                for operation in (lambda: backend.upsert('a', [1, 0]), lambda: backend.delete('a')):
                    with self.assertRaises(ValueError):
                        operation()
                self.server.mode = 'bad-match'
                with self.assertRaises(ValueError):
                    backend.search([1, 0])

    def test_endpoint_policy_and_bounded_configuration_every_gateway(self):
        for name, adapter in ADAPTERS.items():
            if adapter is None:
                continue
            with self.subTest(backend=name):
                for url in ('http://example.invalid', 'http://127.evil.invalid',
                            'http://user:password@127.0.0.1', 'http://127.0.0.1?x=1',
                            'http://127.0.0.1/#fragment', 'file:///tmp/vector'):
                    with self.assertRaises(ValueError):
                        adapter(url)
                for timeout in (0, -1, math.nan, math.inf):
                    with self.assertRaises(ValueError):
                        adapter(self.server.base, timeout=timeout)
                adapter('https://example.invalid/gateway', allow_remote=True)
                adapter('http://127.0.0.2:1234/gateway')

    def test_malformed_match_shapes_fail_consistently(self):
        from unittest.mock import patch
        backend = self.remote('qdrant')
        for row in (None, {}, {'id': 'x'}, {'id': 'x', 'score': True}, {'id': 'x', 'score': '1.0'},
                    {'id': 'x', 'score': 'oops'}, {'id': 'x', 'score': 1, 'metadata': []}):
            with self.subTest(row=row), patch.object(backend, '_call', return_value={'matches': [row]}):
                with self.assertRaises(ValueError):
                    backend.search([1, 0])


if __name__ == '__main__':
    unittest.main()
