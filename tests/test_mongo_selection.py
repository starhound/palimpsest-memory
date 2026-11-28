"""Mongo URI selection obeys the same explicit network policy as native REST."""
import unittest
from unittest.mock import patch
from palimpsest.mongo_vector_backend import MongoVectorStore
from palimpsest.native_search_backends import create_native_vector_backend, native_vector_backend_from_environment

class MongoSelectionTests(unittest.TestCase):
    def test_remote_requires_explicit_optin(self):
        for uri in ['mongodb://remote.invalid','mongodb://localhost,remote.invalid','mongodb+srv://cluster.invalid','mongodb://127.0.0.1.evil.invalid']:
            with self.subTest(uri=uri),self.assertRaises(ValueError):
                MongoVectorStore(2,uri=uri,database='db',collection_name='vectors')
        MongoVectorStore(2,uri='mongodb://remote.invalid',database='db',collection_name='vectors',allow_remote=True)

    def test_uri_shape_and_loopback_ipv6(self):
        for uri in ['mongodb://','mongodb://localhost:bad','mongodb://localhost/#fragment','mongodb://localhost/?x=one#fragment']:
            with self.subTest(uri=uri),self.assertRaises(ValueError):
                MongoVectorStore(2,uri=uri,database='db',collection_name='vectors')
        MongoVectorStore(2,uri='mongodb://[::1]:27017',database='db',collection_name='vectors')

    def test_factory_and_environment_select_mongo_without_io(self):
        with patch('palimpsest.mongo_vector_backend.MongoVectorStore._collection') as call:
            direct=create_native_vector_backend('mongodb','mongodb://localhost','idx',2,database='db',collection_name='vectors')
            env={'PALIMPSEST_NATIVE_VECTOR_BACKEND':'mongodb','PALIMPSEST_NATIVE_VECTOR_URL':'mongodb://localhost','PALIMPSEST_NATIVE_VECTOR_INDEX':'idx','PALIMPSEST_NATIVE_VECTOR_DIMENSION':'2','PALIMPSEST_NATIVE_VECTOR_DATABASE':'db','PALIMPSEST_NATIVE_VECTOR_COLLECTION':'vectors'}
            selected=native_vector_backend_from_environment(env)
            self.assertIsInstance(direct,MongoVectorStore)
            self.assertIsInstance(selected,MongoVectorStore)
            call.assert_not_called()
        del env['PALIMPSEST_NATIVE_VECTOR_DATABASE']
        with self.assertRaises(ValueError):native_vector_backend_from_environment(env)

    def test_research_layer_attaches_mongo_without_contacting_it(self):
        import tempfile
        from pathlib import Path
        from palimpsest.store import Store
        from palimpsest.research import ResearchLayer
        env={'REMOTE_GPU_EMBEDDING_URL':'http://127.0.0.1:19999/v1',
             'PALIMPSEST_EMBEDDING_ENABLED':'1',
             'PALIMPSEST_NATIVE_VECTOR_BACKEND':'mongodb',
             'PALIMPSEST_NATIVE_VECTOR_URL':'mongodb://localhost',
             'PALIMPSEST_NATIVE_VECTOR_INDEX':'idx',
             'PALIMPSEST_NATIVE_VECTOR_DIMENSION':'2',
             'PALIMPSEST_NATIVE_VECTOR_DATABASE':'db',
             'PALIMPSEST_NATIVE_VECTOR_COLLECTION':'vectors'}
        with tempfile.TemporaryDirectory() as root, patch.dict('os.environ',env,clear=True), patch('palimpsest.embedding_provider.RemoteGPUEmbeddingProvider.from_environment'), patch.object(MongoVectorStore,'_collection') as call:
            store=Store(str(Path(root)/'memory.sqlite3'))
            layer=ResearchLayer(store)
            self.assertIsInstance(layer.vector_store,MongoVectorStore)
            self.assertIsNone(layer.vector_store._client)
            call.assert_not_called()
            layer.vector_store.close()
