"""Bound vendor payload allocation on success and HTTP error responses."""
import io
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from palimpsest.native_search_backends import NativeElasticsearchVectorStore

class TrackingResponse(io.BytesIO):
    def __init__(self, body):
        super().__init__(body)
        self.requested=[]
    def read(self, size=-1):
        self.requested.append(size)
        return super().read(size)

class NativeResponseBoundsTests(unittest.TestCase):
    def test_success_response_has_a_finite_allocation_bound(self):
        response=TrackingResponse(b' ' * 65)
        backend=NativeElasticsearchVectorStore('http://127.0.0.1:9200','vectors',2)
        with patch('palimpsest.native_search_backends.MAX_RESPONSE_BYTES',64,create=True), patch('palimpsest.native_search_backends.urlopen',return_value=response):
            with self.assertRaisesRegex(ValueError,'response exceeded'):
                backend._request('GET','')
        self.assertEqual(response.requested,[65])
        self.assertTrue(response.closed)

    def test_404_response_has_same_allocation_bound_and_closes(self):
        response=TrackingResponse(b' ' * 65)
        error=HTTPError('http://127.0.0.1:9200/vectors',404,'missing',{},response)
        backend=NativeElasticsearchVectorStore('http://127.0.0.1:9200','vectors',2)
        with patch('palimpsest.native_search_backends.MAX_RESPONSE_BYTES',64,create=True), patch('palimpsest.native_search_backends.urlopen',side_effect=error):
            with self.assertRaisesRegex(ValueError,'response exceeded'):
                backend._request('GET','',allow_not_found=True)
        self.assertEqual(response.requested,[65])
        self.assertTrue(response.closed)
