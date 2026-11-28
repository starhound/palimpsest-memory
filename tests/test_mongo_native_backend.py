"""Offline PyMongo Collection contracts; not live vendor verification."""
import copy
import importlib
import importlib.util
import math
import sys
import types
import unittest
from unittest import mock

from palimpsest.vector_identity import identity


class Collection:
    def __init__(self):
        self.rows = {}
        self.calls = []
        self.indexes = []
        self.failure = False
        self.results = None

    def call(self, operation, *args, **kwargs):
        self.calls.append((operation, copy.deepcopy(args), copy.deepcopy(kwargs)))
        if self.failure:
            raise RuntimeError('mongodb://sensitive-user:sensitive-pass@private-host/payload')

    def replace_one(self, query, document, **kwargs):
        self.call('replace_one', query, document, **kwargs)
        self.rows[query['_id']] = copy.deepcopy(document)
        return types.SimpleNamespace(acknowledged=True)

    def find_one(self, query):
        self.call('find_one', query)
        return copy.deepcopy(self.rows.get(query['_id']))

    def delete_one(self, query):
        self.call('delete_one', query)
        self.rows.pop(query['_id'], None)
        return types.SimpleNamespace(acknowledged=True)

    def aggregate(self, pipeline, **kwargs):
        self.call('aggregate', pipeline, **kwargs)
        if self.results is not None:
            return iter(copy.deepcopy(self.results))
        spec = pipeline[0]['$vectorSearch']
        rows = []
        for row in self.rows.values():
            score = (1 + sum(a*b for a, b in zip(row['vector'], spec['queryVector']))) / 2
            rows.append({**copy.deepcopy(row), 'score': score})
        return iter(sorted(rows, key=lambda r: -r['score'])[:spec['limit']])

    def list_search_indexes(self, **kwargs):
        self.call('list_search_indexes', **kwargs)
        return iter(copy.deepcopy(self.indexes))


class MongoContracts(unittest.TestCase):
    def backend(self, **kwargs):
        cls = importlib.import_module('palimpsest.mongo_vector_backend').MongoVectorStore
        return cls(dimension=2, collection=self.collection, **kwargs)

    def setUp(self):
        self.collection = Collection()

    def test_native_crud(self):
        self.assertIsNotNone(importlib.util.find_spec('palimpsest.mongo_vector_backend'))
        backend = self.backend()
        self.assertEqual(self.collection.calls, [])
        backend.upsert('a', [3, 0], {'source': 'fixture'})
        self.assertEqual(backend.get('a'), ([1., 0.], {'source': 'fixture'}))
        self.assertEqual(self.collection.calls[0], ('replace_one',
            ({'_id': 'a'}, {'_id': 'a', 'vector': [1., 0.], 'metadata': {'source': 'fixture'}}),
            {'upsert': True}))
        backend.upsert('a', [0, 2])
        self.assertEqual(backend.get('a'), ([0., 1.], {}))
        backend.delete('a')
        backend.delete('a')
        self.assertIsNone(backend.get('a'))
        backend.close()

    def test_bounded_native_cosine_query(self):
        backend = self.backend()
        for key, vector in [('same', [1, 0]), ('orthogonal', [0, 1]), ('opposite', [-1, 0])]:
            backend.upsert(key, vector)
        matches = backend.search([9, 0], 3)
        self.assertEqual([(r.key, r.score) for r in matches],
                         [('same', 1.), ('orthogonal', 0.), ('opposite', -1.)])
        self.assertEqual(self.collection.calls[-1], ('aggregate', ([
            {'$vectorSearch': {'index': 'palimpsest_vector', 'path': 'vector',
              'queryVector': [1., 0.], 'numCandidates': 60, 'limit': 3}},
            {'$limit': 3},
            {'$project': {'_id': 1, 'vector': 1, 'metadata': 1,
                          'score': {'$meta': 'vectorSearchScore'}}}],),
            {'maxTimeMS': 10000, 'batchSize': 3}))
        before = len(self.collection.calls)
        self.assertEqual(backend.search([1, 0], 0), [])
        for limit in (True, 1.5, 1001, '2'):
            with self.assertRaises(ValueError):
                backend.search([1, 0], limit)
        self.assertEqual(len(self.collection.calls), before)
        for score in (math.nan, math.inf, -0.1, 1.1, True, 'secret'):
            self.collection.results = [{'_id': 'a', 'vector': [1, 0], 'metadata': {}, 'score': score}]
            with self.assertRaises(ValueError):
                backend.search([1, 0])
        self.collection.results = [{'_id': 'a', 'vector': [1, 0], 'metadata': {}, 'score': 1.}] * 2
        with self.assertRaises(ValueError):
            backend.search([1, 0])
        self.collection.results = [{'_id': str(i), 'vector': [1, 0], 'metadata': {}, 'score': 1.} for i in range(2)]
        with self.assertRaises(RuntimeError):
            backend.search([1, 0], 1)

    def test_shared_identity_validation_on_writes_and_reads(self):
        backend = self.backend()
        meta = identity({'content': 'fixture', 'namespace': 'ns', 'workspace': 'ws'}, 'model', 2)
        backend.upsert('a', [1, 0], meta)
        self.assertEqual(backend.get('a')[1], meta)
        self.assertEqual(backend.search([1, 0])[0].metadata, meta)
        for field, value in [('namespace', ''), ('workspace', ''), ('model_id', ''),
                             ('dimension', 3), ('content_sha256', 'bad'),
                             ('generation_policy', 'bad'), ('normalized', False)]:
            broken = {**meta, field: value}
            before = len(self.collection.calls)
            with self.assertRaises(ValueError):
                backend.upsert('b', [1, 0], broken)
            self.assertEqual(len(self.collection.calls), before)
            self.collection.rows['a']['metadata'] = broken
            with self.assertRaises(ValueError):
                backend.get('a')
            with self.assertRaises(ValueError):
                backend.search([1, 0])
        self.collection.rows['a'] = {'_id': 'a', 'vector': [2, 0], 'metadata': meta}
        with self.assertRaises(ValueError):
            backend.get('a')
        with self.assertRaises(ValueError):
            backend.search([1, 0])
        for vector in ([], [0, 0], [math.nan, 0], [1, 0, 0], ['sensitive', 0]):
            with self.assertRaises(ValueError) as error:
                backend.upsert('b', vector)
            self.assertNotIn('sensitive', str(error.exception))

    def test_read_only_readiness(self):
        backend = self.backend()
        self.assertEqual(self.collection.calls, [])
        result = backend.inspect()
        self.assertEqual(result['reason'], 'index_missing')
        definition = {'fields': [{'type': 'vector', 'path': 'vector',
                                  'numDimensions': 2, 'similarity': 'cosine'}]}
        self.collection.indexes = [{'name': 'palimpsest_vector', 'type': 'vectorSearch',
            'status': 'READY', 'queryable': True, 'latestDefinition': definition}]
        self.assertTrue(backend.inspect()['ready'])
        self.collection.indexes[0]['queryable'] = False
        self.assertEqual(backend.inspect()['reason'], 'index_not_ready')
        self.collection.indexes[0]['queryable'] = True
        definition['fields'][0]['similarity'] = 'dotProduct'
        self.assertEqual(backend.inspect()['reason'], 'index_mismatch')
        self.collection.failure = True
        result = backend.inspect()
        self.assertEqual(result['reason'], 'backend_unavailable')
        self.assertFalse(result['authoritative'])
        self.assertFalse(result['retention_proof'])
        self.assertNotIn('sensitive', str(result))
        self.assertEqual({c[0] for c in self.collection.calls}, {'list_search_indexes'})

    def test_optional_driver_and_config_boundaries(self):
        module = importlib.import_module('palimpsest.mongo_vector_backend')
        cls = module.MongoVectorStore
        for kwargs in ({}, {'uri': 'bad', 'database': 'db', 'collection_name': 'vectors'},
                       {'collection': self.collection, 'uri': 'mongodb://localhost'},
                       {'collection': self.collection, 'timeout': math.inf},
                       {'collection': self.collection, 'timeout': 'sensitive'},
                       {'collection': self.collection, 'timeout': 0},
                       {'collection': self.collection, 'timeout': True},
                       {'collection': self.collection, 'index': 'bad.name'}):
            with self.assertRaises(ValueError) as error:
                cls(2, **kwargs)
            self.assertNotIn('sensitive', str(error.exception))
        for dimension in (True, 0, '2'):
            with self.assertRaises(ValueError):
                cls(dimension, collection=self.collection)
        uri = 'mongodb://synthetic:synthetic@localhost'
        kwargs = dict(uri=uri, database='db', collection_name='vectors', timeout=1.5)
        with mock.patch.dict(sys.modules, {'pymongo': None}):
            backend = cls(2, **kwargs)
            with self.assertRaisesRegex(RuntimeError, 'optional pymongo driver is required'):
                backend.get('a')
        client = mock.MagicMock()
        client.__getitem__.return_value.__getitem__.return_value = self.collection
        driver = types.SimpleNamespace(MongoClient=mock.Mock(return_value=client))
        with mock.patch.dict(sys.modules, {'pymongo': driver}):
            backend = cls(2, **kwargs)
            driver.MongoClient.assert_not_called()
            backend.get('a')
            driver.MongoClient.assert_called_once_with(uri, connect=False, directConnection=True,
                serverSelectionTimeoutMS=1500, connectTimeoutMS=1500,
                socketTimeoutMS=1500, timeoutMS=1500)
            backend.close()
            client.close.assert_called_once_with()
        backend = self.backend()
        self.collection.failure = True
        import traceback
        for action in (lambda: backend.get('a'), lambda: backend.delete('a'),
                       lambda: backend.upsert('a', [1, 0]), lambda: backend.search([1, 0])):
            with self.assertRaises(RuntimeError) as error:
                action()
            rendered = ''.join(traceback.format_exception(error.exception))
            self.assertNotIn('sensitive', rendered)
            self.assertNotIn('mongodb://', rendered)
            self.assertTrue(error.exception.__suppress_context__)
        for key in ('', None, {'$ne': None}, 'bad\nkey'):
            with self.assertRaises(ValueError):
                backend.get(key)

    def test_uri_resolution_failures_are_sanitized_and_client_can_close(self):
        cls = importlib.import_module('palimpsest.mongo_vector_backend').MongoVectorStore
        client = mock.MagicMock()
        client.__getitem__.side_effect = RuntimeError('sensitive-client-diagnostic')
        driver = types.SimpleNamespace(MongoClient=mock.Mock(return_value=client))
        with mock.patch.dict(sys.modules, {'pymongo': driver}):
            backend = cls(2, uri='mongodb://localhost', database='db', collection_name='vectors')
            with self.assertRaises(RuntimeError) as error:
                backend.get('a')
            self.assertNotIn('sensitive', str(error.exception))
            self.assertTrue(error.exception.__suppress_context__)
            backend.close()
            client.close.assert_called_once_with()
            backend.close()
            client.close.assert_called_once_with()

    def test_query_cursor_is_bounded_and_closed_on_failure(self):
        backend = self.backend()
        class Cursor:
            def __init__(self):
                self.count = 0
                self.closed = False
            def __iter__(self):
                return self
            def __next__(self):
                self.count += 1
                return {'_id': str(self.count), 'vector': [1, 0], 'metadata': {}, 'score': 1.}
            def close(self):
                self.closed = True
        cursor = Cursor()
        with mock.patch.object(self.collection, 'aggregate', return_value=cursor):
            with self.assertRaises(RuntimeError):
                backend.search([1, 0], 2)
        self.assertEqual(cursor.count, 3)
        self.assertTrue(cursor.closed)
        self.collection.indexes = [None]
        self.assertEqual(backend.inspect()['reason'], 'backend_unavailable')
        for row in ({}, {'_id': 'a', 'vector': [1, 0], 'metadata': []},
                    {'_id': 'wrong', 'vector': [1, 0], 'metadata': {}}):
            self.collection.rows['a'] = row
            with self.assertRaises(ValueError):
                backend.get('a')

    def test_unacknowledged_writes_are_not_success(self):
        backend = self.backend()
        result = types.SimpleNamespace(acknowledged=False)
        with mock.patch.object(self.collection, 'replace_one', return_value=result):
            with self.assertRaises(RuntimeError):
                backend.upsert('a', [1, 0])
        with mock.patch.object(self.collection, 'delete_one', return_value=result):
            with self.assertRaises(RuntimeError):
                backend.delete('a')
