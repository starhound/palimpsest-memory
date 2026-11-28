"""Fail closed on partial, misbound or unbounded vendor responses."""
import unittest
from unittest.mock import patch
from palimpsest.native_search_backends import NativeElasticsearchVectorStore as ES, NativeOpenSearchVectorStore as OS
from palimpsest.vector_identity import identity

class NativeIntegrityTests(unittest.TestCase):
    def backend(self):return ES('http://127.0.0.1:9200','vectors',2)
    def hit(self):
        return {'_id':'fact','_index':'vectors','_score':1.,'_source':{'vector':[1.,0.],'metadata':{}}}

    def test_document_readback_binds_requested_id_and_index(self):
        for mutation in [{'_id':'other'},{'_index':'other'}]:
            doc={'found':True,'_id':'fact','_index':'vectors','_source':{'vector':[1.,0.],'metadata':{}}};doc.update(mutation)
            with self.subTest(mutation=mutation),patch.object(self.backend().__class__,'_request',return_value=doc),self.assertRaises(ValueError):self.backend().get('fact')

    def test_document_ack_binds_requested_id_and_index(self):
        doc={'result':'created','_id':'other','_index':'vectors'}
        with patch.object(ES,'_request',return_value=doc),self.assertRaises(ValueError):self.backend().upsert('fact',[1.,0.])

    def test_search_rejects_bad_versioned_identity(self):
        hit=self.hit();meta=identity({'content':'example','namespace':'ns','workspace':'ws'},'m',2);meta['content_sha256']='bad';hit['_source']['metadata']=meta
        with patch.object(ES,'_request',return_value={'hits':{'hits':[hit]}}),self.assertRaises(ValueError):self.backend().search([1.,0.])

    def test_search_rejects_partial_timeout_and_failed_shards(self):
        for fields in [{'timed_out':True},{'_shards':{'failed':1}},{'_shards':{'failed':True}}]:
            response={'hits':{'hits':[]},**fields}
            with self.subTest(fields=fields),patch.object(ES,'_request',return_value=response),self.assertRaises(ValueError):self.backend().search([1.,0.])

    def test_search_rejects_cross_index_hits(self):
        hit=self.hit();hit['_index']='other'
        with patch.object(ES,'_request',return_value={'hits':{'hits':[hit]}}),self.assertRaises(ValueError):self.backend().search([1.,0.])

    def test_outbound_size_rejected_before_network(self):
        with patch('palimpsest.native_search_backends.MAX_REQUEST_BYTES',64,create=True),patch('palimpsest.native_search_backends.urlopen') as call:
            with self.assertRaisesRegex(ValueError,'request exceeded'):self.backend().upsert('fact',[1.,0.],{'text':'x'*100})
        call.assert_not_called()

    def test_opensearch_requires_enabled_knn_setting(self):
        backend=OS('http://127.0.0.1:9200','vectors',2)
        document={'vectors':{'mappings':{'properties':{'vector':backend._field_mapping()}},'settings':{'index':{'knn':'false'}}}}
        with patch.object(backend,'_request',return_value=document):
            self.assertFalse(backend.inspect()['ready'])
            with self.assertRaises(ValueError):backend.initialize()
