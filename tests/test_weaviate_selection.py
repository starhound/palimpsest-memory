"""Pin dimensions and wire the real Weaviate backend into engine selection."""
import unittest
from unittest.mock import patch
from palimpsest.weaviate_vector_backend import WeaviateVectorBackend
from palimpsest.native_search_backends import native_vector_backend_from_environment
from palimpsest.vector_identity import identity

class WeaviateSelectionTests(unittest.TestCase):
    def test_dimension_mismatch_rejected_before_io(self):
        backend=WeaviateVectorBackend('http://127.0.0.1:8080',dimension=2)
        with patch.object(backend,'_request') as call:
            for action in [lambda:backend.upsert('k',[1,0,0]),lambda:backend.search([1,0,0])]:
                with self.assertRaises(ValueError):action()
            call.assert_not_called()

    def test_versioned_read_must_not_repair_nonunit_stored_vector(self):
        backend=WeaviateVectorBackend('http://127.0.0.1:8080',dimension=2)
        meta=identity({'content':'fixture','namespace':'ns','workspace':'ws'},'m',2)
        import json
        obj={'class':backend.class_name,'id':backend.object_id('k'),'vector':[2,0],
             'properties':{'palimpsest_key':'k','palimpsest_metadata':json.dumps(meta)}}
        with patch.object(backend,'_request',return_value=obj),self.assertRaises(ValueError):backend.get('k')

    def test_env_factory_no_network(self):
        env=dict(PALIMPSEST_NATIVE_VECTOR_BACKEND='weaviate',PALIMPSEST_NATIVE_VECTOR_URL='http://127.0.0.1:8080',PALIMPSEST_NATIVE_VECTOR_INDEX='PalimpsestVector',PALIMPSEST_NATIVE_VECTOR_DIMENSION='2')
        with patch('palimpsest.weaviate_vector_backend.urlopen') as call:
            backend=native_vector_backend_from_environment(env)
            self.assertIsInstance(backend,WeaviateVectorBackend)
            self.assertEqual(backend.dimension,2)
            call.assert_not_called()

    def test_record_and_key_bytes_bounded_before_io(self):
        backend=WeaviateVectorBackend('http://127.0.0.1:8080')
        with patch.object(backend,'_request') as call:
            for key in ['x'*513,'key\n']:
                with self.assertRaises(ValueError):backend.get(key)
            call.assert_not_called()

    def test_research_layer_attaches_weaviate_without_network(self):
        import tempfile
        from pathlib import Path
        from palimpsest.store import Store
        from palimpsest.research import ResearchLayer
        env={'REMOTE_GPU_EMBEDDING_URL':'http://127.0.0.1:19999/v1','PALIMPSEST_EMBEDDING_ENABLED':'1',
             'PALIMPSEST_NATIVE_VECTOR_BACKEND':'weaviate','PALIMPSEST_NATIVE_VECTOR_URL':'http://127.0.0.1:8080',
             'PALIMPSEST_NATIVE_VECTOR_INDEX':'PalimpsestVector','PALIMPSEST_NATIVE_VECTOR_DIMENSION':'2'}
        with tempfile.TemporaryDirectory() as root,patch.dict('os.environ',env,clear=True),patch('palimpsest.embedding_provider.RemoteGPUEmbeddingProvider.from_environment'),patch('palimpsest.weaviate_vector_backend.urlopen') as call:
            layer=ResearchLayer(Store(str(Path(root)/'memory.sqlite3')))
            self.assertIsInstance(layer.vector_store,WeaviateVectorBackend)
            self.assertEqual(layer.vector_store.dimension,2)
            call.assert_not_called()
