import unittest
from dataclasses import asdict
from palimpsest import vector_adapters,vector_store
class VectorCompatibilityTests(unittest.TestCase):
    def test_match_payload_has_one_canonical_type_with_legacy_import(self):
        self.assertIs(vector_adapters.RemoteVectorMatch,vector_store.VectorMatch)
        self.assertEqual(asdict(vector_adapters.RemoteVectorMatch('x',.5,{'a':1})),{'key':'x','score':.5,'metadata':{'a':1}})
    def test_backend_catalog_is_single_source_without_dropping_public_names(self):
        self.assertEqual(set(vector_adapters.ADAPTERS),set(vector_store.available_backends()))
        self.assertIsNone(vector_adapters.ADAPTERS['sqlite3'])
    def test_vector_protocol_includes_used_lookup_contract(self):
        self.assertTrue(callable(getattr(vector_store.VectorStore,'get',None)))
