"""Native authentication and explicit configuration have no credential echo path."""
import base64
import io
import unittest
from unittest.mock import patch
from palimpsest.native_search_backends import (NativeElasticsearchVectorStore,NativeOpenSearchVectorStore,native_vector_backend_from_environment)

class NativeAuthenticationTests(unittest.TestCase):
    def test_elasticsearch_encoded_apikey_header(self):
        backend=NativeElasticsearchVectorStore('http://127.0.0.1:9200','vectors',2,api_key='encoded/key==',auth_mode='api_key')
        with patch('palimpsest.native_search_backends.urlopen',return_value=io.BytesIO(b'{}')) as call:
            backend._request('GET','')
        self.assertEqual(call.call_args.args[0].get_header('Authorization'),'ApiKey encoded/key==')

    def test_opensearch_basic_header(self):
        backend=NativeOpenSearchVectorStore('http://127.0.0.1:9200','vectors',2,auth_mode='basic',username='operator',password='fixture-password')
        with patch('palimpsest.native_search_backends.urlopen',return_value=io.BytesIO(b'{}')) as call:
            backend._request('GET','')
        expected=base64.b64encode(b'operator:fixture-password').decode()
        self.assertEqual(call.call_args.args[0].get_header('Authorization'),'Basic '+expected)

    def test_conflicting_and_header_unsafe_credentials_refused(self):
        for kwargs in [dict(auth_mode='basic',username='a',password='b',api_key='c'),dict(auth_mode='basic',username='a:b',password='b'),dict(auth_mode='api_key',api_key='bad key'),dict(api_key='x\tvalue'),dict(auth_mode='none',api_key='secret'),dict(auth_mode='basic',username='a',password='b\n')]:
            with self.subTest(kwargs=sorted(kwargs)),self.assertRaises(ValueError):
                NativeElasticsearchVectorStore('http://127.0.0.1:9200','vectors',2,**kwargs)

class NativeConfigTests(unittest.TestCase):
    def env(self):
        return dict(PALIMPSEST_NATIVE_VECTOR_BACKEND='elasticsearch',PALIMPSEST_NATIVE_VECTOR_URL='http://127.0.0.1:9200',PALIMPSEST_NATIVE_VECTOR_INDEX='vectors',PALIMPSEST_NATIVE_VECTOR_DIMENSION='2')

    def test_backend_selector_never_echoes_value(self):
        env=self.env();env['PALIMPSEST_NATIVE_VECTOR_BACKEND']='SYNTHETIC_SECRET_SELECTOR'
        with self.assertRaises(ValueError) as error:native_vector_backend_from_environment(env)
        self.assertNotIn('SYNTHETIC_SECRET_SELECTOR',str(error.exception))

    def test_remote_boolean_typos_refused(self):
        for value in ['tru','enable','perhaps']:
            env=self.env();env['PALIMPSEST_NATIVE_VECTOR_ALLOW_REMOTE']=value
            with self.subTest(value=value),self.assertRaises(ValueError):native_vector_backend_from_environment(env)

    def test_env_selects_native_auth(self):
        env=self.env();env.update(PALIMPSEST_NATIVE_VECTOR_AUTH_MODE='api_key',PALIMPSEST_NATIVE_VECTOR_API_KEY='encoded-key')
        backend=native_vector_backend_from_environment(env)
        with patch('palimpsest.native_search_backends.urlopen',return_value=io.BytesIO(b'{}')) as call:backend._request('GET','')
        self.assertEqual(call.call_args.args[0].get_header('Authorization'),'ApiKey encoded-key')
