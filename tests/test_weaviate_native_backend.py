import importlib
import json
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch


class WeaviateNativeTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.replies = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_request(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                owner.requests.append((self.command, self.path, json.loads(body) if body else None,
                                       self.headers.get('Authorization')))
                status, payload = owner.replies.pop(0)
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_DELETE = handle_request

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def backend(self, **kwargs):
        module = importlib.import_module('palimpsest.weaviate_vector_backend')
        return module.WeaviateVectorBackend(
            'http://127.0.0.1:%s' % self.server.server_port, **kwargs)

    def object(self, backend, key='original/key', vector=None, metadata=None):
        return {'class': backend.class_name, 'id': backend.object_id(key),
                'vector': vector or [1, 0],
                'properties': {'palimpsest_key': key,
                               'palimpsest_metadata': json.dumps(metadata or {'dimension': 2})}}

    def test_roundtrip_native_create_update_get_delete(self):
        b = self.backend(api_key='synthetic-token')
        self.assertEqual(self.requests, [])
        key = 'original/key'
        uid = b.object_id(key)
        self.assertEqual(str(uuid.UUID(uid)), uid)
        self.assertEqual(uid, self.backend().object_id(key))
        obj = self.object(b)
        self.replies = [(404, {}), (200, obj), (200, obj), (200, obj),
                        (200, obj), (204, {}), (404, {}), (404, {})]
        b.upsert(key, [3, 0], {'dimension': 2})
        b.upsert(key, [1, 0], {'dimension': 2})
        self.assertEqual(b.get(key), ([1.0, 0.0], {'dimension': 2}))
        b.delete(key)
        b.delete(key)
        self.assertIsNone(b.get(key))
        self.assertEqual([r[0] for r in self.requests],
                         ['GET', 'POST', 'GET', 'PUT', 'GET', 'DELETE', 'DELETE', 'GET'])
        self.assertEqual(self.requests[0][1], '/v1/objects/PalimpsestVector/' + uid + '?include=vector')
        self.assertEqual(self.requests[1][1], '/v1/objects')
        self.assertEqual(self.requests[3][1], '/v1/objects/PalimpsestVector/' + uid)
        self.assertEqual(self.requests[1][2], obj)
        self.assertTrue(all(r[3] == 'Bearer synthetic-token' for r in self.requests))

    def test_graphql_cosine_and_bounds(self):
        b = self.backend()
        rows = []
        for key, distance in [('same', 0), ('orthogonal', 1), ('opposite', 2)]:
            obj = self.object(b, key)
            rows.append({**obj['properties'], '_additional': {
                'id': obj['id'], 'vector': [1, 0], 'distance': distance}})
        self.replies = [(200, {'data': {'Get': {b.class_name: rows}}})]
        matches = b.search([1, 0], 3)
        self.assertEqual([m.score for m in matches], [1, 0, -1])
        query = self.requests[0][2]['query']
        self.assertIn('nearVector: {vector: [1.0, 0.0]}', query)
        self.assertIn('limit: 3', query)
        self.assertEqual(self.requests[0][1], '/v1/graphql')
        for limit in [True, 1.5, 1001]:
            with self.assertRaises(ValueError):
                b.search([1, 0], limit)
        self.assertEqual(b.search([1, 0], 0), [])

    def test_validation_and_binding(self):
        b = self.backend()
        for vector, meta in [([0, 0], {}), ([1, 0], {'dimension': 3}),
                             ([1, 0], {'generation_policy': 'bad'})]:
            with self.assertRaisesRegex(ValueError, '^invalid Weaviate record$'):
                b.upsert('key', vector, meta)
        self.assertEqual(self.requests, [])
        obj = self.object(b)
        for change in [{'class': 'Other'}, {'id': str(uuid.uuid4())}, {'vector': [0, 0]},
                       {'properties': {'palimpsest_key': 'wrong', 'palimpsest_metadata': '{}'}}]:
            self.replies = [(200, {**obj, **change})]
            with self.assertRaisesRegex(ValueError, '^malformed Weaviate response$'):
                b.get('original/key')

    def test_sanitized_errors_and_graphql_failures(self):
        b = self.backend(api_key='synthetic-token')
        for code in [302, 401, 403, 422, 500]:
            self.replies = [(code, {'error': 'sensitive-value'})]
            with self.assertRaisesRegex(RuntimeError, '^Weaviate request failed$'):
                b.get('original/key')
        for payload in [{'errors': [{'message': 'sensitive-value'}]},
                        {'data': {'Get': {b.class_name: [{}]}}}]:
            self.replies = [(200, payload)]
            with self.assertRaisesRegex(ValueError, '^malformed Weaviate response$'):
                b.search([1, 0])

    def test_transport_cap_and_close(self):
        b = self.backend()
        module = importlib.import_module('palimpsest.weaviate_vector_backend')

        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.closed = True
            def read(self, size):
                self.size = size
                return b'x' * size

        response = Response()
        with patch.object(module, 'urlopen', return_value=response):
            with self.assertRaisesRegex(RuntimeError, '^Weaviate request failed$'):
                b.get('key')
        self.assertEqual(response.size, 8 * 1024 * 1024 + 1)
        self.assertTrue(response.closed)

    def test_explicit_schema_inspect_and_initialize(self):
        b = self.backend()
        schema = {'class': b.class_name, 'vectorizer': 'none',
                  'vectorIndexConfig': {'distance': 'cosine'},
                  'properties': [{'name': 'palimpsest_key', 'dataType': ['text']},
                                 {'name': 'palimpsest_metadata', 'dataType': ['text']}]}
        self.replies = [(404, {}), (404, {}), (200, schema), (200, schema), (200, schema)]
        self.assertFalse(b.inspect()['ready'])
        b.initialize()
        self.assertTrue(b.inspect()['ready'])
        self.assertEqual([r[0] for r in self.requests], ['GET', 'GET', 'POST', 'GET', 'GET'])
        self.assertEqual(self.requests[2][1], '/v1/schema')
        self.assertEqual(self.requests[2][2], schema)


if __name__ == '__main__':
    unittest.main()
