"""Native vendor safeguard contracts; offline fakes and loopback only.

MongoDB contracts run against an in-process Collection fake imported from the
existing offline module (importing a module never re-runs its TestCases), and
Weaviate contracts run against a loopback HTTP server. These are protocol
safeguards, not live vendor verification, and no driver, Docker or install is
required.
"""
import importlib
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from palimpsest.vector_identity import identity
from tests.test_mongo_native_backend import Collection as NativeCollection


class MongoSafeguardTests(unittest.TestCase):
    """Pre-I/O bounds and readback integrity for the native MongoDB route."""

    def setUp(self):
        self.collection = NativeCollection()

    def backend(self, **kwargs):
        module = importlib.import_module('palimpsest.mongo_vector_backend')
        return module.MongoVectorStore(dimension=2, collection=self.collection, **kwargs)

    def test_pre_driver_encoded_record_bytes_are_bounded(self):
        backend = self.backend()
        before = len(self.collection.calls)
        with self.assertRaises(ValueError):
            backend.upsert('a', [1, 0], {'blob': 'x' * (16 * 1024 * 1024)})
        # Refused before the driver was contacted, and nothing was stored.
        self.assertEqual(len(self.collection.calls), before)
        self.assertNotIn('a', self.collection.rows)
        # A record under the cap still reaches the driver and is acknowledged.
        backend.upsert('a', [1, 0], {'blob': 'x' * (15 * 1024 * 1024)})
        self.assertEqual(len(self.collection.calls), before + 1)
        self.assertEqual(backend.get('a')[1]['blob'][:4], 'xxxx')


    def test_strict_json_metadata_refused_before_io(self):
        backend = self.backend()
        meta = identity({'content': 'fixture', 'namespace': 'ns', 'workspace': 'ws'}, 'm', 2)
        cases = [
            {'x': float('nan')},
            {'x': float('-inf')},
            {1: 'int-key'},
            {True: 'bool-key'},
            {'deep': [{'deeper': {'x': float('nan')}}]},
            {'obj': object()},
            {'raw': b'bytes'},
            {'pair': (1, 2)},
            {'members': {1, 2}},
        ]
        for bad in cases:
            before = len(self.collection.calls)
            with self.assertRaises(ValueError) as error:
                backend.upsert('a', [1, 0], bad)
            self.assertNotIn('sensitive', str(error.exception))
            self.assertEqual(len(self.collection.calls), before)
        self.assertEqual(self.collection.rows, {})
        # Strictly JSON metadata still round-trips through the driver.
        backend.upsert('a', [1, 0], meta)
        self.assertEqual(backend.get('a')[1], meta)
        self.assertEqual(backend.search([1, 0])[0].metadata, meta)


    def test_bounded_readback_metadata_and_payload(self):
        backend = self.backend()
        giant = 'x' * (16 * 1024 * 1024)
        oversized = {'_id': 'a', 'vector': [1, 0], 'metadata': {'blob': giant}}
        self.collection.rows['a'] = oversized
        with self.assertRaises(ValueError) as error:
            backend.get('a')
        self.assertNotIn('sensitive', str(error.exception))
        self.collection.results = [{**oversized, 'score': 1.0}]
        with self.assertRaises(ValueError):
            backend.search([1, 0])
        # In-bounds rows are still returned from get and search.
        self.collection.rows['a'] = {'_id': 'a', 'vector': [1, 0], 'metadata': {'source': 'ok'}}
        self.assertEqual(backend.get('a'), ([1.0, 0.0], {'source': 'ok'}))
        self.collection.results = [{'_id': 'a', 'vector': [1, 0],
                                    'metadata': {'source': 'ok'}, 'score': 1.0}]
        self.assertEqual(backend.search([1, 0])[0].key, 'a')


    def test_search_orders_by_score_then_key(self):
        backend = self.backend()
        self.collection.results = [
            {'_id': 'b', 'vector': [1, 0], 'metadata': {}, 'score': 1.0},
            {'_id': 'a', 'vector': [1, 0], 'metadata': {}, 'score': 1.0},
            {'_id': 'd', 'vector': [0, 1], 'metadata': {}, 'score': 0.5},
            {'_id': 'c', 'vector': [0, 1], 'metadata': {}, 'score': 0.5},
            {'_id': 'low', 'vector': [0, 1], 'metadata': {}, 'score': 0.25},
        ]
        matches = backend.search([1, 0], 10)
        # Highest converted score first; equal scores fall back to key order,
        # independent of the vendor row order.
        self.assertEqual([m.key for m in matches], ['a', 'b', 'c', 'd', 'low'])
        self.assertEqual([m.score for m in matches], [1.0, 1.0, 0.0, 0.0, -0.5])


class WeaviateSafeguardTests(unittest.TestCase):
    """Write acknowledgement and schema integrity for the native REST route."""

    def setUp(self):
        self.requests = []
        self.replies = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_request(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                owner.requests.append((self.command, self.path,
                                       json.loads(body) if body else None))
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
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def backend(self, **kwargs):
        module = importlib.import_module('palimpsest.weaviate_vector_backend')
        kwargs.setdefault('dimension', 2)
        return module.WeaviateVectorBackend(
            'http://127.0.0.1:%d' % self.server.server_port, **kwargs)

    def object(self, backend, key='fixture/key', vector=None, metadata=None):
        return {'class': backend.class_name, 'id': backend.object_id(key),
                'vector': vector or [1.0, 0.0],
                'properties': {'palimpsest_key': key,
                               'palimpsest_metadata': json.dumps(metadata or {'dimension': 2})}}

    def test_write_acknowledgement_matches_requested_content(self):
        b = self.backend()
        key = 'fixture/key'
        good = self.object(b, key, vector=[1.0, 0.0], metadata={'dimension': 2})
        # Matching content is acknowledged.
        self.replies = [(404, {}), (200, good)]
        b.upsert(key, [1, 0], {'dimension': 2})
        # A well-bound echo of the right key but different content is refused.
        for changed in ({'vector': [0.0, 1.0]},
                        {'properties': {'palimpsest_key': key,
                                        'palimpsest_metadata': json.dumps(
                                            {'dimension': 2, 'note': 'changed'})}}):
            obj = {**good, **changed}
            self.replies = [(404, {}), (200, obj)]
            with self.assertRaises(RuntimeError) as error:
                b.upsert(key, [1, 0], {'dimension': 2})
            self.assertNotIn('sensitive', str(error.exception))
        # An acknowledged replacement also requires matching content.
        self.replies = [(200, good), (200, {**good, 'vector': [0.0, 1.0]})]
        with self.assertRaises(RuntimeError):
            b.upsert(key, [1, 0], {'dimension': 2})


    def test_overwrite_protects_incompatible_vector_space(self):
        b = self.backend()
        key = 'fixture/key'
        base_meta = identity({'content': 'fixture', 'namespace': 'ns', 'workspace': 'ws'}, 'modelA', 2)
        existing = self.object(b, key, vector=[1.0, 0.0], metadata=base_meta)
        for field, value in [('model_id', 'modelB'), ('namespace', 'other-ns'),
                             ('workspace', 'other-ws'), ('generation_policy', 'other-policy')]:
            new_meta = {**base_meta, field: value}
            self.replies = [(200, existing),
                            (200, self.object(b, key, vector=[1.0, 0.0], metadata=new_meta))]
            before = len(self.requests)
            with self.assertRaises(ValueError) as error:
                b.upsert(key, [1, 0], new_meta)
            self.assertNotIn('sensitive', str(error.exception))
            # Only the protective GET ran; no write method was issued.
            self.assertTrue(all(r[0] == 'GET' for r in self.requests[before:]))
        # A different dimension is refused even when the backend is unpinned.
        loose = self.backend(dimension=None)
        self.replies = [(200, existing),
                        (200, self.object(loose, key, vector=[1.0, 0.0, 0.0],
                                          metadata={**base_meta, 'dimension': 3}))]
        before = len(self.requests)
        with self.assertRaises(ValueError):
            loose.upsert(key, [1, 0, 0], {**base_meta, 'dimension': 3})
        self.assertTrue(all(r[0] == 'GET' for r in self.requests[before:]))
        # A same-space content revision replaces the object.
        revision = {**base_meta, 'content_sha256': 'f' * 64, 'source_revision': 'rev-2'}
        updated = self.object(b, key, vector=[1.0, 0.0], metadata=revision)
        self.replies = [(200, existing), (200, updated)]
        b.upsert(key, [1, 0], revision)
        self.assertEqual([r[0] for r in self.requests[-2:]], ['GET', 'PUT'])


    def test_schema_duplicate_property_names_refused(self):
        b = self.backend()
        schema = {'class': b.class_name, 'vectorizer': 'none',
                  'vectorIndexConfig': {'distance': 'cosine'},
                  'properties': [{'name': 'palimpsest_key', 'dataType': ['text']},
                                 {'name': 'palimpsest_key', 'dataType': ['text']},
                                 {'name': 'palimpsest_metadata', 'dataType': ['text']}]}
        self.replies = [(200, schema)]
        result = b.inspect()
        self.assertFalse(result['ready'])
        self.assertEqual(result['reason'], 'mapping_mismatch')
        # initialize refuses to bless a duplicate-name schema as a class.
        self.replies = [(404, {}), (200, {}), (200, schema)]
        with self.assertRaises(ValueError):
            b.initialize()


    def test_method_specific_success_statuses_are_validated(self):
        b = self.backend()
        key = 'fixture/key'
        obj = self.object(b, key)
        # DELETE must be acknowledged with 204 No Content.
        self.replies = [(200, {})]
        with self.assertRaises(RuntimeError):
            b.delete(key)
        # GET must return a 200 document; 204 without content is not a match.
        self.replies = [(204, {})]
        with self.assertRaises(RuntimeError):
            b.get(key)
        # PUT replacements answer 200, not 201.
        self.replies = [(200, obj), (201, obj)]
        with self.assertRaises(RuntimeError):
            b.upsert(key, [1, 0], {'dimension': 2})
        # POST creation may answer 200 or 201.
        self.replies = [(404, {}), (201, obj)]
        b.upsert(key, [1, 0], {'dimension': 2})

    def test_write_acknowledgement_tolerates_normalization_roundoff_only(self):
        from palimpsest.vector_identity import unit_vector
        b=self.backend(dimension=3);key='fixture/key'
        values=list(unit_vector([1.,1.,1.]))
        obj=self.object(b,key,vector=values,metadata={'dimension':3})
        self.replies=[(404,{}),(200,obj)]
        b.upsert(key,[1.,1.,1.],{'dimension':3})
        self.replies=[(404,{}),(200,self.object(b,key,vector=[1.,0.,0.],metadata={'dimension':3}))]
        with self.assertRaises(RuntimeError):b.upsert(key,[1.,1.,1.],{'dimension':3})
