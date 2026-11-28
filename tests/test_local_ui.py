"""Actual loopback HTTP integration; synthetic memory and login codes only."""
from contextlib import closing
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from adapters.local_ui import Backend, Viewer

class Fake(BaseHTTPRequestHandler):
    calls=[];scope_mode='complete'
    def log_message(self,*a):pass
    def do_POST(self):
        if self.headers.get('Authorization')!='Bearer synthetic-backend':
            self.send_response(401);self.end_headers();return
        payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(payload)
        if payload['operation']=='health':r={'status':'ok','active_facts':2,'version':'test','namespace':'n','workspace':'w'}
        else:r={'results':[{'id':'fixture','content':'<script>not executable</script> Cedar relay','status':'active','provenance_status':'verified','stale_status':'current','conflict_status':'unresolved','source':'PRIVATE_RAW_SOURCE','conflict_group':'PRIVATE_CONFLICT_GROUP'}] if payload['args']['query']=='Cedar' else []}
        response={'result':r}
        if self.headers.get('X-Palimpsest-Response-Metadata')=='effective-search-scope-v1':
            if Fake.scope_mode=='complete':response['effective_search_scope']={'version':'effective-search-scope-v1','namespace':'n','workspace':'w','workspace_coverage':['authorized_workspace','same_namespace_global'],'visibility_mode':'global_workspace_and_current_principal_owned'}
            elif Fake.scope_mode=='partial':response['effective_search_scope']={'version':'effective-search-scope-v1','namespace':'n'}
            elif Fake.scope_mode=='malformed':response['effective_search_scope']={'version':'future-version','namespace':'should-not-pass'}
        raw=json.dumps(response).encode();self.send_response(200);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)

class ViewerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.fake=ThreadingHTTPServer(('127.0.0.1',0),Fake);Fake.calls=[];Fake.scope_mode='complete'
        self.ui=Viewer(0,Backend('http://127.0.0.1:'+str(self.fake.server_port),'synthetic-backend'),Path(self.tmp.name)/'code')
        for srv in (self.fake,self.ui):
            t=threading.Thread(target=srv.serve_forever,daemon=True);t.start()
            self.addCleanup(srv.server_close)
            self.addCleanup(t.join,3)
            self.addCleanup(srv.shutdown)
        self.base='http://127.0.0.1:'+str(self.ui.server_port)
        self.client=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    def call(self,path,body,extra=None):
        req=urllib.request.Request(self.base+path,data=json.dumps(body).encode(),headers={'Content-Type':'application/json','X-Palimpsest-UI':'1',**(extra or {})})
        try:r=self.client.open(req,timeout=5)
        except urllib.error.HTTPError as e:r=e
        with closing(r):return r.code,json.load(r),dict(r.headers)
    def login(self):
        old=self.ui.code_file.read_text().strip();s,d,h=self.call('/api/login',{'code':old});self.assertEqual(s,200);self.assertNotEqual(old,self.ui.code_file.read_text().strip());self.assertIn('HttpOnly',h['Set-Cookie']);self.assertIn('SameSite=Strict',h['Set-Cookie'])
    def test_live_http_login_health_search_and_logout(self):
        self.assertEqual(self.call('/api/health',{})[0],401);self.assertEqual(Fake.calls,[])
        self.login();self.assertEqual(self.call('/api/health',{})[1]['active_facts'],2)
        s,d,h=self.call('/api/search',{'query':'Cedar'});self.assertEqual(s,200);self.assertEqual(len(d['results']),1);self.assertNotIn('source',d['results'][0]);self.assertNotIn('conflict_group',d['results'][0]);self.assertEqual({key:d['results'][0][key] for key in ('status','provenance_status','stale_status','conflict_status')},{'status':'active','provenance_status':'verified','stale_status':'current','conflict_status':'unresolved'});self.assertIn('<script>',d['results'][0]['content']);self.assertEqual(h['Cache-Control'],'no-store')
        self.assertEqual(d['effective_search_scope']['workspace'],'w')
        self.assertEqual(d['effective_search_scope']['visibility_mode'],'global_workspace_and_current_principal_owned')
        self.assertEqual(self.call('/api/search',{'query':'unrelated'})[1]['results'],[])
        self.assertEqual(self.call('/api/logout',{})[0],200);self.assertEqual(self.call('/api/health',{})[0],401)

    def test_scope_metadata_missing_partial_and_malformed_never_fail_search(self):
        self.login()
        for mode,expected in [('missing',None),('partial',{'version':'effective-search-scope-v1','namespace':'n'}),('malformed',None)]:
            Fake.scope_mode=mode
            status,body,_=self.call('/api/search',{'query':'Cedar'})
            self.assertEqual(status,200,mode);self.assertEqual(len(body['results']),1,mode)
            self.assertEqual(body.get('effective_search_scope'),expected,mode)
        self.assertEqual(Fake.calls[-1],{'operation':'search_hybrid','args':{'query':'Cedar','limit':20,'prefetch':True}})
    def test_origin_host_and_write_refusals(self):
        self.assertEqual(self.call('/api/login',{'code':self.ui.code}, {'Origin':'http://evil.test'})[0],403)
        self.assertEqual(self.call('/api/login',{'code':self.ui.code}, {'Host':'evil.test'})[0],403)
        self.login();n=len(Fake.calls)
        for path,body in [('/api/dispatch',{'operation':'remember'}),('/api/search',{'query':''}),('/api/search',{'query':'Cedar','workspace':'foreign'}),('/api/health',{'operation':'forget'})]:self.assertEqual(self.call(path,body)[0],400)
        self.assertEqual(len(Fake.calls),n)
    def test_code_mode_and_rate_limit(self):
        self.assertEqual(self.ui.code_file.stat().st_mode&0o777,0o600)
        for _ in range(10):self.assertEqual(self.call('/api/login',{'code':'incorrect'})[0],401)
        self.assertEqual(self.call('/api/login',{'code':self.ui.code})[0],429)
    def test_backend_target_and_write_refusals(self):
        for listen in ['0.0.0.0','192.0.2.20','::1']:
            with self.assertRaises(ValueError):Viewer(0,self.ui.backend,Path(self.tmp.name)/'unused',listen=listen)
        for target in ['http://example.test:15400','http://user:pass@127.0.0.1:15400','http://127.0.0.1:15400/evil','https://127.0.0.1:15400']:
            with self.assertRaises(ValueError):Backend(target,'synthetic-backend')
        with self.assertRaises(ValueError):self.ui.backend.read('remember',{})
    def test_provider_failure_not_empty_success(self):
        self.login();self.ui.backend.token='invalid';s,d,_=self.call('/api/search',{'query':'Cedar'});self.assertEqual(s,503);self.assertNotIn('results',d)

    def test_provider_brand_assets_stay_local_and_cannot_read_other_files(self):
        for name, mime in [('google-drive.png','image/png'),('onedrive.svg','image/svg+xml'),
                           ('github.svg','image/svg+xml'),('gitlab.svg','image/svg+xml')]:
            with self.client.open(self.base+'/local_ui_assets/providers/'+name,timeout=5) as response:
                self.assertEqual(response.status,200)
                self.assertEqual(response.headers['Content-Type'],mime)
                self.assertEqual(response.headers['X-Content-Type-Options'],'nosniff')
                self.assertGreater(len(response.read()),100)
        for name in ('memory-marker.svg','repository-marker.svg'):
            with self.client.open(self.base+'/local_ui_assets/map/'+name,timeout=5) as response:
                self.assertEqual(response.status,200)
                self.assertEqual(response.headers['Content-Type'],'image/svg+xml')
                self.assertEqual(response.headers['X-Content-Type-Options'],'nosniff')
                self.assertIn(b'<svg',response.read())
        for path in ['providers/sources.json','providers/../local_ui.py',
                     'providers/github.svg/../../local_ui.py','providers/unknown.svg',
                     'map/../local_ui.py','map/unknown.svg']:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.client.open(self.base+'/local_ui_assets/'+path,timeout=5)
            with closing(caught.exception) as response:
                self.assertEqual(response.code,404)
        self.assertEqual(Fake.calls,[])

    def test_bundled_font_assets_have_font_mime_without_backend_access(self):
        for name in ('inter-latin.woff2','plex-mono-latin-regular.woff2',
                     'plex-mono-latin-medium.woff2','plex-mono-latin-semibold.woff2'):
            with self.client.open(self.base+'/local_ui_assets/fonts/'+name,timeout=5) as response:
                self.assertEqual(response.headers['Content-Type'],'font/woff2')
                self.assertEqual(response.headers['X-Content-Type-Options'],'nosniff')
                self.assertEqual(response.read(4),b'wOF2')
        self.assertEqual(Fake.calls,[])

    def test_unicode_login_is_refused(self):
        self.assertEqual(self.call('/api/login',{'code':'\u2603'})[0],401)

    def test_tls_login_and_secure_cookie(self):
        import shutil, ssl, subprocess, socket
        if not shutil.which('openssl'):self.skipTest('openssl required to generate disposable test certificate')
        cert=Path(self.tmp.name)/'cert.pem';key=Path(self.tmp.name)/'key.pem'
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=127.0.0.1','-addext','subjectAltName=IP:127.0.0.1','-keyout',str(key),'-out',str(cert)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=15)
        tls=Viewer(0,self.ui.backend,Path(self.tmp.name)/'tls-code',cert=cert,key=key)
        thread=threading.Thread(target=tls.serve_forever,daemon=True);thread.start()
        self.addCleanup(tls.server_close);self.addCleanup(thread.join,3);self.addCleanup(tls.shutdown)
        self.base='https://127.0.0.1:'+str(tls.server_port)
        self.client=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(cert))),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        # A raw client that never starts its handshake must not block accepts.
        stalled=socket.create_connection(('127.0.0.1',tls.server_port),timeout=3)
        try:
            s,_,h=self.call('/api/login',{'code':tls.code});self.assertEqual(s,200);self.assertIn('; Secure',h['Set-Cookie'])
            self.assertEqual(self.call('/api/health',{})[0],200)
        finally:stalled.close()

if __name__=='__main__':unittest.main()
