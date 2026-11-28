"""Common backend readback and readiness semantics."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from palimpsest.backend_lifecycle import ExplicitSQLiteBackend
from palimpsest.vector_store import SQLiteVectorStore
from palimpsest.vector_identity import identity
from palimpsest.weaviate_vector_backend import WeaviateVectorBackend

class BackendReadContractTests(unittest.TestCase):
    def test_explicit_sqlite_refuses_wrong_dimension_and_nonunit_identity(self):
        with tempfile.TemporaryDirectory() as root:
            path=str(Path(root)/'vectors.db')
            writer=SQLiteVectorStore(path)
            writer.upsert('wrong-dimension',[1.,0.,0.])
            meta=identity({'content':'example','namespace':'ns','workspace':'ws'},'m',2)
            writer.upsert('corrupt-norm',[1.,0.],meta)
            writer.db.execute("UPDATE palimpsest_vectors SET vector='[2.0,0.0]' WHERE key='corrupt-norm'")
            writer.db.commit()
            writer.close()
            reader=ExplicitSQLiteBackend(path,2)
            before=Path(path).read_bytes()
            for key in ('wrong-dimension','corrupt-norm'):
                with self.subTest(key=key),self.assertRaises(ValueError):reader.get(key)
            self.assertEqual(before,Path(path).read_bytes())

    def test_readiness_reports_have_shared_safe_shape(self):
        backend=WeaviateVectorBackend('http://127.0.0.1:8080',dimension=2)
        for response,reason in [(None,'index_missing'),({'class':'wrong'},'mapping_mismatch')]:
            with patch.object(backend,'_request',return_value=response):
                result=backend.inspect()
            self.assertFalse(result['ready']);self.assertEqual(result['reason'],reason)
            self.assertEqual(result['backend'],'weaviate');self.assertEqual(result['dimension'],2)
            self.assertFalse(result['authoritative']);self.assertFalse(result['retention_proof'])
        with patch.object(backend,'_request',side_effect=RuntimeError('secret-endpoint')):
            result=backend.inspect()
        self.assertEqual(result['reason'],'backend_unavailable')
        self.assertNotIn('secret',str(result))
        with tempfile.TemporaryDirectory() as root:
            reader=ExplicitSQLiteBackend(str(Path(root)/'missing'),2)
            result=reader.inspect()
            self.assertEqual(result['backend'],'sqlite3');self.assertEqual(result['dimension'],2)
            self.assertFalse(result['authoritative']);self.assertFalse(result['retention_proof'])
