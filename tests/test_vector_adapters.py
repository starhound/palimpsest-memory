import json, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from palimpsest.vector_adapters import ADAPTERS

class Handler(BaseHTTPRequestHandler):
    calls=[]
    def do_POST(self):
        n=int(self.headers.get("Content-Length",0)); body=json.loads(self.rfile.read(n) or b"{}")
        self.__class__.calls.append((self.command,self.path,dict(self.headers),body))
        if self.path.endswith("/search"):
            out={"matches":[{"id":"fact-1","score":0.91,"metadata":{"source":"test"}}]}
        else: out={"ok":True}
        raw=json.dumps(out).encode(); self.send_response(200); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_DELETE(self): self.do_POST()
    def log_message(self,*args): pass

class AdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server=HTTPServer(("127.0.0.1",0),Handler); cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True); cls.thread.start(); cls.base=f"http://127.0.0.1:{cls.server.server_port}"; Handler.calls=[]
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        assert not cls.thread.is_alive()
    def test_every_declared_backend_round_trips(self):
        for name, adapter_cls in ADAPTERS.items():
            if adapter_cls is None: continue
            with self.subTest(backend=name):
                a=adapter_cls(self.base, api_key="adapter-secret")
                a.upsert("fact-1", [1.0,0.0], {"source":"test"})
                rows=a.search([1.0,0.0], 3)
                self.assertEqual(rows[0].key,"fact-1")
                self.assertEqual(rows[0].metadata["source"],"test")
                a.delete("fact-1")
        self.assertEqual(len(Handler.calls), sum(x is not None for x in ADAPTERS.values())*3)
        self.assertTrue(all(call[2].get("Authorization")=="Bearer adapter-secret" for call in Handler.calls))
    def test_remote_endpoint_requires_explicit_opt_in(self):
        for name, adapter_cls in ADAPTERS.items():
            if adapter_cls is None: continue
            with self.subTest(backend=name), self.assertRaises(ValueError): adapter_cls("http://example.invalid", api_key="x")

if __name__=="__main__": unittest.main()
