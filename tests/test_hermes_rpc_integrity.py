"""Hermes RPC correlation, response bounds and credential origin fences."""
import json,unittest
from unittest.mock import patch
from tests.test_hermes_provider_isolation import load_provider

class Response:
    def __init__(self,payload):
        self.raw=payload if isinstance(payload,bytes) else json.dumps(payload).encode()
        self.headers={};self.closed=False;self.read_sizes=[]
    def __enter__(self):return self
    def __exit__(self,*args):self.closed=True
    def read(self,size):self.read_sizes.append(size);return self.raw[:size]

class RPCIntegrityTests(unittest.TestCase):
    def test_rejects_wrong_response_id_and_bad_envelope(self):
        for data in [
            {'jsonrpc':'2.0','id':99,'result':{'ok':True}},
            {'jsonrpc':'2.0','id':True,'result':{'ok':True}},
            {'jsonrpc':'2.0','id':'1','result':{'ok':True}},
            {'jsonrpc':'1.0','id':1,'result':{}},
            {'id':1,'result':{}},
            {'jsonrpc':'2.0','id':1},
            {'jsonrpc':'2.0','id':1,'result':{},'error':{'message':'secret-canary'}},
        ]:
            with self.subTest(data=data):
                m=load_provider();p=m.PalimpsestProvider();response=Response(data)
                with patch.object(m.urllib.request,'urlopen',return_value=response):
                    with self.assertRaises((ValueError,RuntimeError)) as caught:p._rpc('tools/call',{},retry=False)
                self.assertTrue(response.closed);self.assertNotIn('secret-canary',str(caught.exception))
        m=load_provider();p=m.PalimpsestProvider();response=Response({'jsonrpc':'2.0','id':1,'result':{'ok':True}})
        with patch.object(m.urllib.request,'urlopen',return_value=response):
            self.assertEqual(p._rpc('tools/call',{},retry=False),{'ok':True})

    def test_response_size_limit_detects_truncation_before_parsing(self):
        m=load_provider();p=m.PalimpsestProvider()
        prefix=b'{"jsonrpc":"2.0","id":1,"result":{}}'
        response=Response(prefix+b' '*(4*1024*1024-len(prefix))+b'x')
        with patch.object(m.urllib.request,'urlopen',return_value=response):
            with self.assertRaises(ValueError):p._rpc('tools/call',{},retry=False)
        self.assertEqual(response.read_sizes,[4*1024*1024+1]);self.assertTrue(response.closed)

    def test_strict_response_json_rejects_duplicate_keys_and_invalid_utf8(self):
        samples=[b'{"jsonrpc":"2.0","id":99,"id":1,"result":{}}',
                 b'{"jsonrpc":"2.0","id":1,"result":{"x":NaN}}',
                 b'{"jsonrpc":"2.0","id":1,"result":{"x":"\xff"}}']
        for raw in samples:
            with self.subTest(raw=raw):
                m=load_provider();p=m.PalimpsestProvider();response=Response(raw)
                with patch.object(m.urllib.request,'urlopen',return_value=response):
                    with self.assertRaises(ValueError):p._rpc('tools/call',{},retry=False)
                self.assertTrue(response.closed)

    def test_stream_accepts_notifications_and_multiline_matching_result(self):
        m=load_provider();p=m.PalimpsestProvider()
        raw=(b': keepalive\r\n\r\n'
             b'event: message\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\r\n\r\n'
             b'event: message\r\ndata: {"jsonrpc":"2.0",\r\ndata: "id":1,"result":{"ok":true}}\r\n\r\n')
        response=Response(raw);response.headers={'Content-Type':'text/event-stream'}
        with patch.object(m.urllib.request,'urlopen',return_value=response):
            self.assertEqual(p._rpc('tools/call',{},retry=False),{'ok':True})
        self.assertTrue(response.closed)

    def test_ambiguous_stream_cannot_select_first_of_multiple_results(self):
        m=load_provider();p=m.PalimpsestProvider()
        raw=b'data: {"jsonrpc":"2.0","id":1,"result":{}}\n\ndata: {"jsonrpc":"2.0","id":1,"result":{}}\n\n'
        with patch.object(m.urllib.request,'urlopen',return_value=Response(raw)):
            with self.assertRaises(ValueError):p._rpc('tools/call',{},retry=False)
