import json, tempfile, threading, unittest
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from adapters.global_http import serve

class GlobalHTTPTests(unittest.TestCase):
    def test_opt_in_search_scope_uses_authorized_execution_context_and_keeps_default_shape(self):
        with tempfile.TemporaryDirectory() as d:
            srv=serve(Path(d)/'m.sqlite3','127.0.0.1',0,'test-token',workspace='ops-prod')
            t=threading.Thread(target=srv.serve_forever,daemon=True); t.start()
            self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
            url='http://127.0.0.1:%d/v1/dispatch'%srv.server_port
            base={'Authorization':'Bearer test-token','X-Palimpsest-Agent':'codex','Content-Type':'application/json'}
            body=json.dumps({'operation':'search_hybrid','args':{'query':'scope contract fixture','limit':20,'prefetch':True}}).encode()
            response=urlopen(Request(url,data=body,headers=base)); ordinary=json.loads(response.read())
            self.assertEqual(set(ordinary),{'result'})
            response=urlopen(Request(url,data=body,headers={**base,'X-Palimpsest-Response-Metadata':'effective-search-scope-v1'})); scoped=json.loads(response.read())
            self.assertEqual(set(scoped),{'result','effective_search_scope'})
            self.assertEqual(scoped['result'],ordinary['result'])
            self.assertEqual(scoped['effective_search_scope'],{
                'version':'effective-search-scope-v1',
                'namespace':srv.RequestHandlerClass.service.store.namespace,
                'workspace':'ops-prod',
                'workspace_coverage':['authorized_workspace','same_namespace_global'],
                'visibility_mode':'global_workspace_and_current_principal_owned',
            })
            encoded=json.dumps(scoped['effective_search_scope'])
            for private in ('codex','remote','test-token'):
                self.assertNotIn(private,encoded)

    def test_search_scope_metadata_header_is_versioned_and_search_only(self):
        with tempfile.TemporaryDirectory() as d:
            srv=serve(Path(d)/'m.sqlite3','127.0.0.1',0,'test-token')
            t=threading.Thread(target=srv.serve_forever,daemon=True); t.start()
            self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
            url='http://127.0.0.1:%d/v1/dispatch'%srv.server_port
            base={'Authorization':'Bearer test-token','X-Palimpsest-Agent':'codex','Content-Type':'application/json'}
            for operation,args,version in [('health',{},'effective-search-scope-v1'),('search_hybrid',{'query':'fixture'},'effective-search-scope-v2')]:
                request=Request(url,data=json.dumps({'operation':operation,'args':args}).encode(),headers={**base,'X-Palimpsest-Response-Metadata':version})
                with self.assertRaises(HTTPError) as denied:urlopen(request)
                self.assertEqual(denied.exception.code,400)
                denied.exception.close()

    def test_authenticated_session_open_put_list_contract(self):
        with tempfile.TemporaryDirectory() as d:
            srv=serve(Path(d)/'m.sqlite3','127.0.0.1',0,'test-token'); t=threading.Thread(target=srv.serve_forever,daemon=True); t.start(); self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
            url='http://127.0.0.1:%d/v1/dispatch'%srv.server_port
            try:
                urlopen(Request(url,data=b'x',headers={'Content-Type':'application/json'}))
                self.fail('unauthorized dispatch unexpectedly succeeded')
            except HTTPError as exc:
                self.assertEqual(exc.code,401)
                exc.close()
            h={'Authorization':'Bearer test-token','X-Palimpsest-Agent':'codex','Content-Type':'application/json'}
            def dispatch(operation,args):
                r=urlopen(Request(url,data=json.dumps({'operation':operation,'args':args}).encode(),headers=h))
                return json.loads(r.read())['result']
            opened=dispatch('session_open',{})
            self.assertTrue(opened['id'])
            self.assertEqual(opened['session_id'],opened['id'])
            session_id=opened['session_id']
            added=dispatch('session_put',{'session_id':session_id,'content':'http working memory'})
            self.assertEqual(added['content'],'http working memory')
            listed=dispatch('session_list',{'session_id':session_id})
            self.assertTrue(any(row['id']==session_id and row['session_id']==session_id for row in listed['results']))
            fetched=dispatch('session_get',{'session_id':session_id})
            self.assertEqual(fetched['results'][0]['content'],'http working memory')

    def test_authenticated_health_and_dispatch(self):
        with tempfile.TemporaryDirectory() as d:
            srv=serve(Path(d)/'m.sqlite3','127.0.0.1',0,'test-token'); t=threading.Thread(target=srv.serve_forever,daemon=True); t.start(); self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
            url='http://127.0.0.1:%d'%srv.server_port
            try:
                urlopen(url+'/v1/health')
                self.fail('unauthorized request unexpectedly succeeded')
            except HTTPError as exc:
                self.assertEqual(exc.code,401)
                exc.close()
            h={'Authorization':'Bearer test-token','X-Palimpsest-Agent':'codex'}
            data=json.dumps({'operation':'remember','args':{'content':'global server memory','source':'test'}}).encode()
            r=urlopen(Request(url+'/v1/dispatch',data=data,headers={**h,'Content-Type':'application/json'}))
            self.assertEqual(json.loads(r.read())['result']['content'],'global server memory')
            r=urlopen(Request(url+'/v1/health',headers=h)); self.assertEqual(json.loads(r.read())['status'],'ok')

    def test_remote_client_retrieves_rows_over_authenticated_http(self):
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity
        with tempfile.TemporaryDirectory() as d:
            srv=serve(Path(d)/'m.sqlite3','localhost',0,'test-token')
            t=threading.Thread(target=srv.serve_forever,daemon=True); t.start()
            self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
            client=RemoteClient('http://localhost:%d'%srv.server_port,'test-token',Identity('codex','remote','global'))
            saved=client.remember('remote retrieval works','http-test')
            # Fresh rows carry explicit legacy provenance and are refused by the
            # retrieval gate until repaired over the same authenticated surface.
            repaired=client._request('provenance_repair',{'id':saved['id'],'user_confirmed':True})
            self.assertTrue(repaired['repair_applied']); self.assertEqual(repaired['classification'],'verified')
            rows=client.search('remote retrieval works')
            self.assertEqual([row['id'] for row in rows],[saved['id']])
            self.assertEqual(rows[0]['content'],'remote retrieval works')


if __name__=='__main__': unittest.main()
