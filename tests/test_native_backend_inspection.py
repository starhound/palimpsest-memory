"""Read-only native backend readiness inspection, never implicit initialization."""
from unittest.mock import patch
from tests import test_native_search_backends as fixtures

class NativeBackendInspectionTests(fixtures.NativeSearchBackendTests):
    def test_inspection_missing_index_does_not_create(self):
        backend=self.backend('elasticsearch')
        result=backend.inspect()
        self.assertFalse(result['ready'])
        self.assertEqual(result['reason'],'index_missing')
        self.assertEqual([c[0] for c in self.server.calls],['GET'])
        self.assertEqual(self.server.indexes,{})

    def test_inspection_validates_mapping_and_hides_endpoint(self):
        for name in ('elasticsearch','opensearch'):
            backend=self.backend(name)
            backend.initialize()
            self.server.calls=[]
            result=backend.inspect()
            self.assertTrue(result['ready'])
            self.assertEqual(result['backend'],name)
            self.assertFalse(result['retention_proof'])
            self.assertNotIn('fixture-key',str(result))
            self.assertNotIn(self.server.base,str(result))
            self.assertEqual([c[0] for c in self.server.calls],['GET'])
            self.server.indexes[self.INDEX]['mappings']['properties']['vector'][backend.dims_key]=3
            self.assertEqual(backend.inspect()['reason'],'mapping_mismatch')
            self.server.indexes={}

    def test_inspection_transport_failure_has_fixed_reason(self):
        backend=self.backend('elasticsearch')
        with patch.object(backend,'_request',side_effect=RuntimeError('secret-endpoint')):
            self.assertEqual(backend.inspect()['reason'],'backend_unavailable')
