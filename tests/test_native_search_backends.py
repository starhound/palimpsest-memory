"""Native Elasticsearch/OpenSearch vector protocol adapters under a fake node.

These are loopback protocol contract tests: the fixture implements the real
document and kNN search REST surface subset. They are not live integration
evidence for any vendor deployment and make no deletion-proof claims.
"""
import json
import math
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from palimpsest.vector_adapters import ADAPTERS, RemoteVectorAdapter
from palimpsest.native_search_backends import (
    NATIVE_BACKENDS,
    NativeElasticsearchVectorStore,
    NativeOpenSearchVectorStore,
    create_native_vector_backend,
    native_vector_backend_from_environment,
)


class SearchNode(BaseHTTPRequestHandler):
    """Fake Elasticsearch/OpenSearch node implementing the REST subset."""

    def _body(self):
        raw = self.rfile.read(int(self.headers.get('Content-Length', 0) or 0))
        return json.loads(raw) if raw else None

    def _record(self, body):
        self.server.calls.append((self.command, self.path, body,
                                  self.headers.get('Authorization'),
                                  self.headers.get('Content-Type')))

    def _send(self, status, payload):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _reject(self):
        if (self.server.api_key is not None
                and self.headers.get('Authorization') != 'Bearer ' + self.server.api_key):
            self._send(401, {'error': 'unauthorized'})
            return True
        return False

    def _injected(self):
        mode = self.server.mode
        if mode == 'slow':
            time.sleep(0.1)
        if mode == 'error':
            self._send(503, {'error': 'fixture failure'})
            return True
        if mode == 'redirect':
            self.send_response(302)
            self.send_header('Location', self.server.base + '/redirected')
            self.end_headers()
            return True
        if mode == 'malformed':
            self._send(200, b'not JSON')
            return True
        if mode == 'bad-ack' and self.command in ('PUT', 'DELETE'):
            self._send(200, {'result': 'bogus'})
            return True
        return False

    def _segments(self):
        return [segment for segment in self.path.split('/') if segment]

    def _index(self):
        index = self._segments()[0]
        if index not in self.server.indexes:
            self._send(404, {'error': 'index_not_found_exception', 'status': 404})
            return None
        return index

    def do_PUT(self):
        body = self._body()
        self._record(body)
        if self._reject() or self._injected():
            return
        segments = self._segments()
        index = segments[0]
        if len(segments) == 1:
            if index in self.server.indexes:
                self._send(400, {'error': 'resource_already_exists_exception'})
            else:
                self.server.indexes[index] = body or {}
                self.server.created = body
                self._send(200, {'acknowledged': True, 'index': index})
            return
        if index not in self.server.indexes:
            self._send(404, {'error': 'index_not_found_exception', 'status': 404})
            return
        if len(segments) != 3 or segments[1] != '_doc':
            self._send(400, {'error': 'bad request'})
            return
        key = segments[2]
        created = key not in self.server.rows
        self.server.rows[key] = body
        self._send(201 if created else 200,
                   {'_index': index, '_id': key,
                    'result': 'created' if created else 'updated'})

    def do_GET(self):
        self._record(None)
        if self._reject() or self._injected():
            return
        index = self._index()
        if index is None:
            return
        segments = self._segments()
        if len(segments) == 1:
            self._send(200, {index: self.server.indexes[index]})
            return
        if len(segments) == 3 and segments[1] == '_doc':
            key = segments[2]
            if key in self.server.rows:
                self._send(200, {'_index': index, '_id': key, 'found': True,
                                 '_source': self.server.rows[key]})
            else:
                self._send(404, {'_index': index, '_id': key, 'found': False})
            return
        self._send(400, {'error': 'bad request'})

    def do_DELETE(self):
        self._record(None)
        if self._reject() or self._injected():
            return
        index = self._index()
        if index is None:
            return
        segments = self._segments()
        if len(segments) == 3 and segments[1] == '_doc':
            key = segments[2]
            if key in self.server.rows:
                del self.server.rows[key]
                self._send(200, {'_index': index, '_id': key, 'result': 'deleted'})
            else:
                self._send(404, {'_index': index, '_id': key, 'result': 'not_found'})
            return
        self._send(400, {'error': 'bad request'})

    def do_POST(self):
        body = self._body()
        self._record(body)
        if self._reject() or self._injected():
            return
        index = self._index()
        if index is None:
            return
        segments = self._segments()
        if len(segments) == 2 and segments[1] == '_search':
            self._send(200, self._search(body))
            return
        self._send(400, {'error': 'bad request'})

    def _search(self, body):
        knn = body.get('knn') if isinstance(body, dict) else None
        if isinstance(knn, dict) and 'query_vector' in knn:  # Elasticsearch dialect
            query, k = knn['query_vector'], int(knn['k'])
        else:  # OpenSearch dialect
            spec = next(iter(body['query']['knn'].values()))
            query, k = spec['vector'], int(spec['k'])
        rows = []
        for key, source in self.server.rows.items():
            vector = source.get(self.server.vector_field, [])
            if len(vector) != len(query):
                continue
            rows.append((sum(a * b for a, b in zip(query, vector)), key, source))
        rows.sort(key=lambda row: (-row[0], row[1]))
        hits = [{'_index': self._segments()[0], '_id': key, '_score': (1.0 + score) / 2.0,
                 '_source': source} for score, key, source in rows[:k]]
        return {'took': 1, 'hits': {'total': {'value': len(hits), 'relation': 'eq'},
                                    'hits': hits}}

    def log_message(self, *_):
        pass


class NativeSearchBackendTests(unittest.TestCase):
    def test_copied_client_retargeted_to_document_index_does_not_trust_authority_alias(self):
        from copy import copy
        from palimpsest.domains.vectors.native_search_backends import NativeOpenSearchVectorStore
        authority = NativeOpenSearchVectorStore('http://127.0.0.1:9200', 'authority', 4)
        authority._accept_verified_concrete_index('generation-one')
        document = copy(authority)
        document.index = 'documents'
        self.assertEqual(document._response_index, 'documents')
        self.assertEqual(authority._response_index, 'generation-one')
        with self.assertRaisesRegex(ValueError, 'malformed lifecycle acknowledgement'):
            document._lifecycle_ack({'_id': 'a', '_index': 'generation-one', 'result': 'created'},
                                    'a', ('created',))

    INDEX = 'native-vectors'

    def stop_server(self):
        self.server.shutdown()
        # Timed-out clients do not cancel admitted requests. Non-daemon
        # handlers must finish before this fixture's state can be discarded.
        self.server.server_close()
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())

    def setUp(self):
        # Never reuse mutable server state across tests (including subclasses).
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), SearchNode)
        self.server.daemon_threads = False
        self.server.base = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True
        )
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.server.vector_field = 'vector'
        self.server.mode = 'normal'
        self.server.api_key = 'fixture-key'
        self.server.rows = {}
        self.server.calls = []
        self.server.indexes = {}
        self.server.created = None

    def preset(self, name, dimension=2):
        if name == 'elasticsearch':
            return {self.INDEX: {'mappings': {'properties': {'vector': {
                'type': 'dense_vector', 'dims': dimension, 'index': True,
                'similarity': 'cosine'}}}}}
        return {self.INDEX: {'mappings': {'properties': {'vector': {
            'type': 'knn_vector', 'dimension': dimension}}}}}

    def backend(self, name, dimension=2, **kwargs):
        kwargs.setdefault('api_key', 'fixture-key')
        return NATIVE_BACKENDS[name](self.server.base, self.INDEX, dimension, **kwargs)

    def test_custom_field_writes_and_cosine_scores(self):
        self.server.vector_field = 'embedding'
        self.server.indexes = self.preset('elasticsearch')
        backend = self.backend('elasticsearch', vector_field='embedding')
        backend.upsert('opposite', [-1., 0.])
        self.assertIn('embedding', self.server.rows['opposite'])
        self.assertAlmostEqual(backend.search([1., 0.])[0].score, -1.)

    def test_initialize_creates_then_validates_without_rewriting(self):
        for name in NATIVE_BACKENDS:
            self.server.indexes = {}
            self.server.calls = []
            backend = self.backend(name)
            backend.initialize()
            self.assertEqual(len([c for c in self.server.calls if c[0] == 'PUT']), 1)
            backend.initialize()
            self.assertEqual(len([c for c in self.server.calls if c[0] == 'PUT']), 1)
            self.server.indexes[self.INDEX]['mappings']['properties']['vector'][backend.dims_key] = 3
            with self.assertRaises(ValueError): backend.initialize()

    def test_opensearch_custom_field_preserves_protocol_vector_keyword(self):
        backend = self.backend('opensearch', vector_field='embedding')
        self.assertEqual(backend._search_body((1., 0.), 2),
                         {'size': 2, 'query': {'knn': {'embedding': {'vector': [1., 0.], 'k': 2}}}})

    def test_native_inventory_is_separate_from_legacy_gateway_mode(self):
        self.assertEqual(set(NATIVE_BACKENDS), {'elasticsearch', 'opensearch'})
        self.assertIs(NATIVE_BACKENDS['elasticsearch'], NativeElasticsearchVectorStore)
        self.assertIs(NATIVE_BACKENDS['opensearch'], NativeOpenSearchVectorStore)
        for name, cls in NATIVE_BACKENDS.items():
            with self.subTest(backend=name):
                # The generic gateway adapters remain available as the legacy mode.
                self.assertEqual(ADAPTERS[name].backend, name)
                self.assertTrue(issubclass(ADAPTERS[name], RemoteVectorAdapter))
                self.assertFalse(issubclass(cls, RemoteVectorAdapter))

    def test_constructor_performs_endpoint_policy_validation(self):
        for name, cls in NATIVE_BACKENDS.items():
            with self.subTest(backend=name):
                for url in ('http://example.invalid', 'http://127.evil.invalid',
                            'http://user:password@127.0.0.1', 'http://127.0.0.1?x=1',
                            'http://127.0.0.1/#fragment', 'file:///tmp/vector',
                            'http://127.0.0.1 /vector'):
                    with self.subTest(url=url), self.assertRaises(ValueError):
                        cls(url, self.INDEX, 2)
                for timeout in (0, -1, math.nan, math.inf, 301):
                    with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                        cls(self.server.base, self.INDEX, 2, timeout=timeout)
                for key in ('with\nnewline', 'with\rreturn', object(), 123):
                    with self.assertRaises(ValueError):
                        cls(self.server.base, self.INDEX, 2, api_key=key)
                cls('https://example.invalid/search', self.INDEX, 2, allow_remote=True)
                self.assertEqual(self.server.calls, [])

    def test_constructor_validates_index_dimension_and_field(self):
        for name, cls in NATIVE_BACKENDS.items():
            with self.subTest(backend=name):
                for index in ('', 'Native', 'NATIVE', '-native', '_native', '+native',
                              '.', '..', 'native vectors', 'native/vectors',
                              'native:vectors', 'native*vectors', 'n' * 256, None, 7):
                    with self.subTest(index=index), self.assertRaises(ValueError):
                        cls(self.server.base, index, 2)
                for dimension in (0, -2, 2.5, '2', True, None):
                    with self.assertRaises(ValueError):
                        cls(self.server.base, self.INDEX, dimension)
                for field in ('', 'vec.tor', 'vec tor', 'vec/tor', None, 7):
                    with self.assertRaises(ValueError):
                        cls(self.server.base, self.INDEX, 2, vector_field=field)
                store = cls(self.server.base, self.INDEX, 2,
                            vector_field='embedding_vector')
                self.assertEqual(store.index, self.INDEX)
                self.assertEqual(store.dimension, 2)
                self.assertEqual(store.vector_field, 'embedding_vector')
                self.assertEqual(self.server.calls, [])

    def test_explicit_bearer_without_key_refuses_before_any_request(self):
        for name, cls in NATIVE_BACKENDS.items():
            with self.subTest(backend=name):
                for missing in (None, ''):
                    with self.subTest(api_key=missing), self.assertRaises(ValueError) as raised:
                        cls(self.server.base, self.INDEX, 2,
                            auth_mode='bearer', api_key=missing)
                    self.assertNotIn(self.server.base, str(raised.exception))
                with self.assertRaises(ValueError) as raised:
                    create_native_vector_backend(name, self.server.base, self.INDEX, 2,
                                                 auth_mode='bearer')
                self.assertNotIn(self.server.base, str(raised.exception))
                with self.assertRaises(ValueError):
                    cls(self.server.base, self.INDEX, 2, auth_mode='api_key')
        self.assertEqual(self.server.calls, [])

    def test_auth_mode_defaults_never_silently_downgrade_explicit_modes(self):
        cls = NativeElasticsearchVectorStore
        # An explicit mode must never degrade to an unauthenticated request.
        for mode in ('bearer', 'api_key'):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                cls(self.server.base, self.INDEX, 2, auth_mode=mode)
        # A supplied key keeps the historical bearer default; no key means none.
        self.assertEqual(cls(self.server.base, self.INDEX, 2,
                             api_key='fixture-key')._authorization,
                         'Bearer fixture-key')
        self.assertIsNone(cls(self.server.base, self.INDEX, 2)._authorization)
        self.assertIsNone(cls(self.server.base, self.INDEX, 2,
                              auth_mode='none')._authorization)
        with self.assertRaises(ValueError):
            cls(self.server.base, self.INDEX, 2, auth_mode='none', api_key='fixture-key')
        self.assertEqual(self.server.calls, [])

    def test_factory_selects_native_backends_and_refuses_others(self):
        store = create_native_vector_backend('elasticsearch', self.server.base,
                                             self.INDEX, 2)
        self.assertIsInstance(store, NativeElasticsearchVectorStore)
        store = create_native_vector_backend('opensearch', self.server.base,
                                              self.INDEX, 3)
        self.assertIsInstance(store, NativeOpenSearchVectorStore)
        self.assertEqual(store.dimension, 3)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "explicit.sqlite3")
            sqlite = create_native_vector_backend("sqlite3", None, None, 2, path=path)
            self.assertEqual(sqlite.backend, "sqlite3")
            self.assertFalse(os.path.exists(path))
            sqlite.close()
        # SQLite must not reinterpret a vendor URL as a local database path.
        with self.assertRaises(ValueError):
            create_native_vector_backend("sqlite3", self.server.base, self.INDEX, 2)
        for name in ('weaviate', 'mongo_atlas_vector', 'qdrant', '',
                     None, 'Elasticsearch', 'gateway'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                create_native_vector_backend(name, self.server.base, self.INDEX, 2)
        self.assertEqual(self.server.calls, [])


    def test_upsert_get_delete_search_protocol_roundtrip(self):
        for name in NATIVE_BACKENDS:
            with self.subTest(backend=name):
                self.server.rows = {}
                self.server.calls = []
                self.server.indexes = self.preset(name)
                backend = self.backend(name)
                try:
                    backend.upsert('fact-1', [1.0, 0.0], {'source': 'fixture'})
                    backend.upsert('fact-2', [0.0, 1.0])
                    put = [c for c in self.server.calls
                           if c[0] == 'PUT' and c[1].endswith('/_doc/fact-1')]
                    self.assertEqual(len(put), 1)
                    self.assertEqual(put[0][2],
                                     {'vector': [1.0, 0.0], 'metadata': {'source': 'fixture'}})
                    self.assertEqual(put[0][3], 'Bearer fixture-key')
                    self.assertEqual(put[0][4], 'application/json')
                    # A repeated upsert of the same key is an update, still acknowledged.
                    backend.upsert('fact-1', [-1.0, 0.0], {'source': 'revised'})
                    self.assertEqual(backend.get('fact-1')[0], [-1.0, 0.0])
                    self.assertEqual(backend.get('fact-1')[1], {'source': 'revised'})
                    self.assertIsNone(backend.get('absent-1'))
                    self.assertEqual([m.key for m in backend.search([1.0, 0.0])],
                                      ['fact-2', 'fact-1'])
                    self.assertEqual([m.key for m in backend.search([1.0, 0.0], 1)],
                                      ['fact-2'])
                    self.assertAlmostEqual(backend.search([1.0, 0.0], 1)[0].score, 0.0)
                    self.assertEqual(backend.search([1.0, 0.0], 1)[0].metadata, {})
                    self.assertEqual(backend.search([1.0, 0.0])[1].metadata,
                                     {'source': 'revised'})
                    backend.delete('fact-2')
                    backend.delete('fact-2')  # idempotent: absent documents are not an error
                    self.assertIsNone(backend.get('fact-2'))
                    self.assertEqual([m.key for m in backend.search([1.0, 0.0])], ['fact-1'])
                    self.assertEqual(backend.search([1.0, 0.0], 0), [])
                    self.assertEqual(backend.search([1.0, 0.0], -2), [])
                    for limit in ('3', 1.5, None):
                        with self.assertRaises(ValueError):
                            backend.search([1.0, 0.0], limit)
                    with self.assertRaises(ValueError):
                        backend.search([1.0, 0.0, 0.0])
                    before = len(self.server.calls)
                    self.assertEqual(backend.search([1.0, 0.0], 0), [])
                    self.assertEqual(backend.search([1.0, 0.0], -2), [])
                    self.assertEqual(len(self.server.calls), before)
                    for vector in ([], [0.0, 0.0], [math.nan, 1.0], [3.0, 0.0, 0.0]):
                        with self.assertRaises(ValueError):
                            backend.upsert('invalid', vector)
                    with self.assertRaises(ValueError):
                        backend.upsert('invalid', [1.0, 0.0], {'dimension': 3})
                    self.assertEqual(len(self.server.calls), before)
                finally:
                    backend.close()

    def test_search_request_body_matches_real_knn_dialects(self):
        self.server.indexes = self.preset('elasticsearch')
        es = self.backend('elasticsearch')
        es.upsert('a', [1.0, 0.0])
        es.upsert('b', [0.0, 1.0])
        rows = es.search([1.0, 0.0], 1)
        call = self.server.calls[-1]
        self.assertEqual(call[0], 'POST')
        self.assertEqual(call[1], f'/{self.INDEX}/_search')
        self.assertEqual(call[2], {'size': 1, 'knn': {
            'field': 'vector', 'query_vector': [1.0, 0.0], 'k': 1, 'num_candidates': 10}})
        self.assertEqual(rows[0].key, 'a')
        self.assertAlmostEqual(rows[0].score, 1.0)
        self.assertEqual(rows[0].metadata, {})

        self.server.indexes = self.preset('opensearch')
        self.server.rows = {}
        os_backend = self.backend('opensearch')
        os_backend.upsert('a', [1.0, 0.0])
        os_backend.upsert('b', [0.0, 1.0])
        rows = os_backend.search([1.0, 0.0], 1)
        call = self.server.calls[-1]
        self.assertEqual(call[0], 'POST')
        self.assertEqual(call[1], f'/{self.INDEX}/_search')
        self.assertEqual(call[2], {'size': 1, 'query': {'knn': {
            'vector': {'vector': [1.0, 0.0], 'k': 1}}}})
        self.assertEqual(rows[0].key, 'a')
        self.assertAlmostEqual(rows[0].score, 1.0)

    def test_search_limit_is_bounded_by_the_knn_protocol(self):
        self.server.indexes = self.preset('elasticsearch')
        backend = self.backend('elasticsearch')
        with self.assertRaises(ValueError):
            backend.search([1.0, 0.0], 10001)
        self.assertEqual(self.server.calls, [])

    def test_vectors_are_normalized_before_transport(self):
        self.server.indexes = self.preset('elasticsearch')
        backend = self.backend('elasticsearch')
        backend.upsert('a', [3.0, 0.0])
        self.assertEqual(self.server.calls[-1][2], {'vector': [1.0, 0.0], 'metadata': {}})
        rows = backend.search([5.0, 0.0])
        self.assertEqual(self.server.calls[-1][2]['knn']['query_vector'], [1.0, 0.0])
        self.assertAlmostEqual(rows[0].score, 1.0)

    def test_document_keys_are_validated_before_any_request(self):
        for name in NATIVE_BACKENDS:
            with self.subTest(backend=name):
                self.server.rows = {}
                self.server.calls = []
                self.server.indexes = self.preset(name)
                backend = self.backend(name)
                for key in ('', ' ', 'doc/key', '..', '.', 'doc key', 'doc#key',
                            'doc?key', 'a&b', 'a%20b', 'x' * 513):
                    with self.subTest(key=key):
                        for operation in (lambda: backend.upsert(key, [1.0, 0.0]),
                                         lambda: backend.get(key),
                                         lambda: backend.delete(key)):
                            with self.assertRaises(ValueError):
                                operation()
                self.assertEqual(self.server.calls, [])

    def test_upsert_validates_versioned_identity_metadata(self):
        from palimpsest.vector_identity import identity
        self.server.indexes = self.preset('elasticsearch')
        backend = self.backend('elasticsearch')
        row = {'content': 'fixture content', 'namespace': 'ns', 'workspace': 'ws'}
        complete = identity(row, 'fixture-model', 2)
        backend.upsert('fact-1', [1.0, 0.0], complete)
        document = backend.get('fact-1')
        self.assertEqual(document[1]['model_id'], 'fixture-model')
        self.assertEqual(document[1]['dimension'], 2)
        self.assertEqual(document[1]['generation_policy'],
                         complete['generation_policy'])
        for mutated in ({**complete, 'dimension': 3},
                        {**complete, 'generation_policy': 'other-v9'},
                        {**complete, 'content_sha256': '0' * 63},
                        {**complete, 'normalized': False},
                        {**complete, 'namespace': ''},
                        {**complete, 'model_id': ''}):
            with self.subTest(mutated=mutated), self.assertRaises(ValueError):
                backend.upsert('fact-1', [1.0, 0.0], mutated)

    def select(self, environ):
        return native_vector_backend_from_environment(environ)

    def selector_env(self, backend='elasticsearch', **overrides):
        env = {
            'PALIMPSEST_NATIVE_VECTOR_BACKEND': backend,
            'PALIMPSEST_NATIVE_VECTOR_URL': self.server.base,
            'PALIMPSEST_NATIVE_VECTOR_INDEX': self.INDEX,
            'PALIMPSEST_NATIVE_VECTOR_DIMENSION': '2',
            'PALIMPSEST_NATIVE_VECTOR_API_KEY': 'fixture-key',
            'PALIMPSEST_NATIVE_VECTOR_TIMEOUT': '10',
            'PALIMPSEST_NATIVE_VECTOR_FIELD': 'vector',
        }
        env.update(overrides)
        return {key: value for key, value in env.items() if value is not None}

    def test_environment_selection_builds_each_native_backend(self):
        for name, cls in NATIVE_BACKENDS.items():
            with self.subTest(backend=name):
                self.server.calls = []
                backend = self.select(self.selector_env(
                    name, **{'PALIMPSEST_NATIVE_VECTOR_DIMENSION': '3',
                             'PALIMPSEST_NATIVE_VECTOR_TIMEOUT': '7.5'}))
                self.assertIs(type(backend), cls)
                self.assertEqual(backend.base_url, self.server.base)
                self.assertEqual(backend.index, self.INDEX)
                self.assertEqual(backend.dimension, 3)
                self.assertEqual(backend.api_key, 'fixture-key')
                self.assertEqual(backend.timeout, 7.5)
                self.assertEqual(backend.vector_field, 'vector')
                self.assertEqual(self.server.calls, [])  # no request, no initialize
                backend.close()

    def test_environment_selection_defaults_and_absence(self):
        env = self.selector_env('opensearch')
        for key in ('PALIMPSEST_NATIVE_VECTOR_API_KEY',
                    'PALIMPSEST_NATIVE_VECTOR_TIMEOUT',
                    'PALIMPSEST_NATIVE_VECTOR_FIELD'):
            env.pop(key)
        backend = self.select(env)
        self.assertIs(type(backend), NativeOpenSearchVectorStore)
        self.assertIsNone(backend.api_key)
        self.assertEqual(backend.timeout, 10.0)
        self.assertEqual(backend.vector_field, 'vector')
        backend.close()
        self.assertIsNone(self.select({}))
        self.assertIsNone(self.select({'PALIMPSEST_NATIVE_VECTOR_URL': self.server.base}))
        self.assertEqual(self.server.calls, [])

    def test_environment_bearer_without_key_refuses(self):
        env = self.selector_env('elasticsearch',
                                **{'PALIMPSEST_NATIVE_VECTOR_AUTH_MODE': 'bearer'})
        env.pop('PALIMPSEST_NATIVE_VECTOR_API_KEY')
        with self.assertRaises(ValueError) as raised:
            self.select(env)
        self.assertNotIn(self.server.base, str(raised.exception))
        # Unknown modes refuse too, without echoing the configured value.
        unknown = {**env, 'PALIMPSEST_NATIVE_VECTOR_AUTH_MODE': 'SYNTHETIC_SECRET_MODE'}
        with self.assertRaises(ValueError) as raised:
            self.select(unknown)
        self.assertNotIn('SYNTHETIC_SECRET_MODE', str(raised.exception))
        self.assertEqual(self.server.calls, [])

    def test_environment_default_auth_mode_is_derived_from_an_explicit_key(self):
        with_key = self.selector_env('opensearch')
        backend = self.select(with_key)
        self.assertEqual(backend._authorization, 'Bearer fixture-key')
        backend.close()
        without_key = self.selector_env('opensearch')
        without_key.pop('PALIMPSEST_NATIVE_VECTOR_API_KEY')
        backend = self.select(without_key)
        self.assertEqual(backend.api_key, None)
        self.assertIsNone(backend._authorization)
        backend.close()
        self.assertEqual(self.server.calls, [])

    def test_environment_selection_rejects_bad_configuration(self):
        base = self.selector_env()
        bad = [
            {**base, 'PALIMPSEST_NATIVE_VECTOR_BACKEND': 'weaviate'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_BACKEND': 'sqlite3'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_BACKEND': 'Elasticsearch'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_BACKEND': ''},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_URL': None},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_URL': ''},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_URL': 'http://es.example.invalid:9200'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_INDEX': None},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_INDEX': 'Native Vectors'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_DIMENSION': None},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_DIMENSION': ''},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_DIMENSION': 'two'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_DIMENSION': '2.5'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_DIMENSION': '0'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_TIMEOUT': 'soon'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_TIMEOUT': '0'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_TIMEOUT': '301'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_FIELD': 'vec.tor'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_FIELD': 'vec tor'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_API_KEY': 'key\nwith-newline'},
            {**base, 'PALIMPSEST_NATIVE_VECTOR_API_KEY': 'key\rreturn'},
        ]
        for env in bad:
            with self.subTest(variables=sorted(env)):
                with self.assertRaises(ValueError) as raised:
                    self.select(env)
                self.assertNotIn('fixture-key', str(raised.exception))
                self.assertNotIn(self.server.base, str(raised.exception))
        self.assertEqual(self.server.calls, [])  # rejection happens before any request

    def test_environment_selection_allow_remote_is_explicit(self):
        remote = 'https://search.example.invalid:9200'
        for value in (None, '', 'no', 'false', '0', 'off'):
            env = self.selector_env(**{'PALIMPSEST_NATIVE_VECTOR_URL': remote})
            if value is None:
                env.pop('PALIMPSEST_NATIVE_VECTOR_ALLOW_REMOTE', None)
            else:
                env['PALIMPSEST_NATIVE_VECTOR_ALLOW_REMOTE'] = value
            with self.subTest(allow_remote=value), self.assertRaises(ValueError):
                self.select(env)
        backend = self.select({**self.selector_env(**{'PALIMPSEST_NATIVE_VECTOR_URL': remote}),
                               'PALIMPSEST_NATIVE_VECTOR_ALLOW_REMOTE': '1'})
        self.assertEqual(backend.base_url, remote)
        backend.close()
        self.assertEqual(self.server.calls, [])

    def test_selected_backend_fails_closed_before_explicit_initialize(self):
        for name in NATIVE_BACKENDS:
            with self.subTest(backend=name):
                self.server.indexes = {}  # no index exists anywhere
                self.server.calls = []
                backend = self.select(self.selector_env(name))
                for operation in (lambda: backend.upsert('fact-1', [1.0, 0.0]),
                                  lambda: backend.get('fact-1'),
                                  lambda: backend.search([1.0, 0.0]),
                                  lambda: backend.delete('fact-1')):
                    with self.assertRaises(RuntimeError):
                        operation()
                # Operations failed closed and never created the index.
                self.assertEqual([c for c in self.server.calls
                                   if c[0] == 'PUT' and c[1] == f'/{self.INDEX}'], [])
                backend.initialize()  # the only index-creation path stays explicit
                created = [c for c in self.server.calls
                           if c[0] == 'PUT' and c[1] == f'/{self.INDEX}']
                self.assertEqual(len(created), 1)
                backend.upsert('fact-1', [1.0, 0.0], {'source': 'fixture'})
                self.assertEqual(backend.get('fact-1')[1], {'source': 'fixture'})
                backend.close()

    def test_selected_backend_rejects_malformed_http(self):
        for name in NATIVE_BACKENDS:
            with self.subTest(backend=name):
                self.server.indexes = self.preset(name)
                self.server.rows = {}
                self.server.mode = 'malformed'
                backend = self.select(self.selector_env(name))
                for operation in (lambda: backend.upsert('fact-1', [1.0, 0.0]),
                                  lambda: backend.get('fact-1'),
                                  lambda: backend.search([1.0, 0.0]),
                                  lambda: backend.delete('fact-1')):
                    with self.assertRaises(ValueError):
                        operation()
                backend.close()

    def test_selected_backend_requests_are_time_bounded(self):
        for name in NATIVE_BACKENDS:
            with self.subTest(backend=name):
                self.server.indexes = self.preset(name)
                self.server.rows = {}
                self.server.mode = 'slow'  # the node delays every response
                backend = self.select(self.selector_env(
                    name, **{'PALIMPSEST_NATIVE_VECTOR_TIMEOUT': '0.05'}))
                started = time.monotonic()
                with self.assertRaises(RuntimeError):
                    backend.search([1.0, 0.0])
                self.assertLess(time.monotonic() - started, 5.0)
                with self.assertRaises(RuntimeError):
                    backend.upsert('fact-1', [1.0, 0.0])
                backend.close()

    def test_selected_backend_refuses_redirects(self):
        for name in NATIVE_BACKENDS:
            with self.subTest(backend=name):
                self.server.indexes = self.preset(name)
                self.server.rows = {}
                self.server.mode = 'redirect'
                backend = self.select(self.selector_env(name))
                for operation in (lambda: backend.upsert('fact-1', [1.0, 0.0]),
                                  lambda: backend.get('fact-1'),
                                  lambda: backend.search([1.0, 0.0]),
                                  lambda: backend.delete('fact-1')):
                    with self.assertRaises(RuntimeError) as raised:
                        operation()
                    self.assertNotIn(self.server.base, str(raised.exception))
                # No request ever followed the redirect target.
                self.assertEqual([c for c in self.server.calls
                                   if 'redirected' in c[1]], [])
                backend.close()

    def test_selected_backend_auth_failures_never_leak_credentials(self):
        for name in NATIVE_BACKENDS:
            with self.subTest(backend=name):
                self.server.indexes = self.preset(name)
                self.server.rows = {}
                self.server.api_key = 'fixture-key'
                for bad_key in ('wrong-key', '', None):
                    env = self.selector_env(name)
                    if bad_key is None:
                        env.pop('PALIMPSEST_NATIVE_VECTOR_API_KEY')
                    else:
                        env['PALIMPSEST_NATIVE_VECTOR_API_KEY'] = bad_key
                    backend = self.select(env)
                    with self.assertRaises(RuntimeError) as raised:
                        backend.upsert('fact-1', [1.0, 0.0])
                    self.assertNotIn('fixture-key', str(raised.exception))
                    self.assertNotIn('wrong-key', str(raised.exception))
                    call = self.server.calls[-1]
                    self.assertEqual(call[3], None if bad_key in (None, '') else 'Bearer ' + bad_key)
                    backend.close()

    def test_selected_backend_custom_field_roundtrip(self):
        self.server.vector_field = 'embedding'
        self.server.indexes = self.preset('elasticsearch')
        self.server.rows = {}
        backend = self.select(self.selector_env(
            'elasticsearch', **{'PALIMPSEST_NATIVE_VECTOR_FIELD': 'embedding'}))
        backend.upsert('fact-1', [1.0, 0.0], {'source': 'fixture'})
        self.assertIn('embedding', self.server.rows['fact-1'])
        self.assertNotIn('vector', self.server.rows['fact-1'])
        self.assertEqual(backend.get('fact-1')[1], {'source': 'fixture'})
        self.assertEqual(backend.search([1.0, 0.0])[0].key, 'fact-1')
        self.assertEqual(self.server.calls[-1][2]['knn']['field'], 'embedding')
        backend.close()

    def test_selected_backend_preserves_and_validates_metadata(self):
        from palimpsest.vector_identity import identity
        for name in NATIVE_BACKENDS:
            with self.subTest(backend=name):
                self.server.indexes = self.preset(name)
                self.server.rows = {}
                backend = self.select(self.selector_env(name))
                row = {'content': 'fixture content', 'namespace': 'ns', 'workspace': 'ws'}
                complete = identity(row, 'fixture-model', 2)
                backend.upsert('fact-1', [1.0, 0.0], complete)
                self.assertEqual(backend.get('fact-1')[1], complete)
                self.assertEqual(backend.search([1.0, 0.0])[0].metadata, complete)
                before = len(self.server.calls)
                for mutated in ({**complete, 'dimension': 3},
                                {**complete, 'normalized': False},
                                {**complete, 'model_id': ''}):
                    with self.assertRaises(ValueError):
                        backend.upsert('fact-1', [1.0, 0.0], mutated)
                self.assertEqual(len(self.server.calls), before)  # rejected before transport
                # Stored documents carry exactly the caller metadata; no credentials.
                document = self.server.rows['fact-1']
                self.assertEqual(document, {'vector': [1.0, 0.0], 'metadata': complete})
                self.assertNotIn('fixture-key', json.dumps(document))
                backend.close()

    def test_engine_environment_selection_wires_research_layer(self):
        from palimpsest.research import ResearchLayer
        from palimpsest.store import Store
        from palimpsest.vector_store import SQLiteVectorStore
        provider_env = {
            'REMOTE_GPU_EMBEDDING_URL': self.server.base + '/embeddings',
            'REMOTE_GPU_EMBEDDING_MODEL': 'fixture-model',
        }
        selector = self.selector_env('opensearch')
        with tempfile.TemporaryDirectory() as tmp:
            # Explicit selection creates the real engine backend with no startup
            # network: no request is made and no index is created.
            self.server.calls = []
            with mock.patch.dict(os.environ, {**provider_env, **selector}, clear=True):
                research = ResearchLayer(Store(os.path.join(tmp, 'engine.sqlite3')))
                self.assertIs(type(research.vector_store), NativeOpenSearchVectorStore)
                self.assertEqual(research.vector_store.index, self.INDEX)
                self.assertIsNotNone(research.vector_provider)
                self.assertEqual(self.server.calls, [])
                research.vector_store.close()
            # Absent selector keeps the default local derived vector store.
            with mock.patch.dict(os.environ, dict(provider_env), clear=True):
                research = ResearchLayer(Store(os.path.join(tmp, 'default.sqlite3')))
                self.assertIs(type(research.vector_store), SQLiteVectorStore)
                research.vector_store.close()
            # Provider construction failure still falls back to deterministic
            # retrieval; the native store is not attached without a provider.
            with mock.patch.dict(os.environ, {
                    'REMOTE_GPU_EMBEDDING_URL': self.server.base + '/embeddings',
                    **selector}, clear=True):
                research = ResearchLayer(Store(os.path.join(tmp, 'fallback.sqlite3')))
                self.assertIsNone(research.vector_provider)
                self.assertIsNone(research.vector_store)
                self.assertIsInstance(research.embedding_search('anything'), list)
            # A valid selector with enrichment disabled attaches nothing.
            with mock.patch.dict(os.environ, {
                    'PALIMPSEST_EMBEDDING_ENABLED': '0', **selector}, clear=True):
                research = ResearchLayer(Store(os.path.join(tmp, 'disabled.sqlite3')))
                self.assertIsNone(research.vector_provider)
                self.assertIsNone(research.vector_store)
            # Invalid explicit configuration is rejected during engine
            # construction, including with enrichment disabled.
            incomplete = {**provider_env, **selector}
            incomplete.pop('PALIMPSEST_NATIVE_VECTOR_DIMENSION')
            bad_envs = [
                {**provider_env, **selector,
                 'PALIMPSEST_NATIVE_VECTOR_BACKEND': 'weaviate'},
                incomplete,
                {**provider_env, **selector,
                 'PALIMPSEST_NATIVE_VECTOR_URL': 'http://es.example.invalid:9200'},
                {'PALIMPSEST_EMBEDDING_ENABLED': '0', **selector,
                 'PALIMPSEST_NATIVE_VECTOR_BACKEND': 'qdrant'},
            ]
            reject_store = Store(os.path.join(tmp, 'reject.sqlite3'))
            for env in bad_envs:
                with self.subTest(variables=sorted(env)):
                    with mock.patch.dict(os.environ, env, clear=True):
                        with self.assertRaises(ValueError):
                            ResearchLayer(reject_store)
            self.assertEqual(self.server.calls, [])


if __name__ == '__main__':
    unittest.main()
