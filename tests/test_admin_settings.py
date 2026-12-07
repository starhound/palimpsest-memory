"""Disposable real Service + authenticated HTTP + dashboard settings acceptance."""
import http.cookiejar
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import APIHandler
from adapters.http_admission import BoundedHTTPServer as ThreadingHTTPServer
from adapters.local_ui import Backend, Viewer
from contracts.operations import ContractError, IdempotencyConflict
from palimpsest.embedding_provider import RemoteGPUEmbeddingProvider
from palimpsest.service import Service
from palimpsest.store import Store
from tests.embedding_transport_fixture import embedding_response


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,{},clear=True);self.env.start();self.addCleanup(self.env.stop)
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'fixture.sqlite3',namespace='fixture',workspace='fixture')
        self.service=Service(self.store,require_principal=True)
        self.provider=RemoteGPUEmbeddingProvider('http://127.0.0.1:9','SYNTHETIC_HIDDEN_MODEL',api_key='SYNTHETIC_HIDDEN_SECRET')
        self.service.research.vector_provider=self.provider
        self.tokens={};self.principals={}
        for role in ('agent','read-write','admin'):
            token='synthetic-'+role
            self.service.security.provision(role,'fixture','fixture',role,token=token)
            self.tokens[role]=token;self.principals[role]=self.service.security.authenticate(token)
    def read(self,role='admin'):
        return self.service.dispatch('engine_settings_read',{},principal=self.principals[role])
    def update(self,version,changes,role='admin'):
        return self.service.dispatch('engine_settings_update',{'expected_version':version,'changes':changes},principal=self.principals[role])
    def snapshot(self):
        with self.store._connection() as db:
            return tuple(db.iterdump())
    def test_effective_inventory_redaction_and_actual_provider_readback(self):
        before=self.read();raw=json.dumps(before)
        for secret in ('SYNTHETIC_HIDDEN_SECRET','SYNTHETIC_HIDDEN_MODEL','127.0.0.1:9','api_key'):
            self.assertNotIn(secret,raw)
        self.assertFalse(self.read('agent')['can_update'])
        result=self.update(before['version'],{'embedding_timeout':2.5,'embedding_recovery_timeout':12})
        self.assertEqual(result['outcome'],'applied');self.assertFalse(result['staged']);self.assertFalse(result['restart_required'])
        self.assertEqual(result['version'],self.read()['version'])
        # Actual existing request path consumes the new timeout; no real network.
        response = embedding_response(b'{"data":[{"index":0,"embedding":[1,0]}]}')
        with patch('palimpsest.embedding_provider.urlopen', return_value=response) as call:
            self.provider.embed(['disposable'])
        self.assertEqual(call.call_args.kwargs['timeout'],2.5)
        self.assertEqual(self.provider.recovery_timeout,12)
        rows=self.store.audit_list(operation='engine_settings_update')
        self.assertEqual(len(rows),1)
        self.assertEqual(json.loads(rows[0]['principal'])[0],self.principals['admin'].principal_id)
        self.assertEqual(rows[0]['details']['before']['embedding_timeout'],10)
        self.assertEqual(rows[0]['details']['after']['embedding_timeout'],2.5)
    def test_denied_invalid_stale_no_database_or_effective_change(self):
        version=self.read()['version']
        for role in ('agent','read-write'):
            before=self.snapshot()
            with self.assertRaises(PermissionError):self.update(version,{'embedding_timeout':2},role)
            self.assertEqual(before,self.snapshot());self.assertEqual(self.provider.timeout,10)
        for changes in ({},{'endpoint':'SYNTHETIC_SECRET'},{'embedding_batch_size':1},{'embedding_timeout':True},
                        {'embedding_timeout':'2'},{'embedding_timeout':None},{'embedding_timeout':float('nan')},
                        {'embedding_timeout':float('inf')},{'embedding_timeout':0},{'embedding_timeout':61},
                        {'embedding_timeout':10**1000},{'embedding_timeout':2,'embedding_recovery_timeout':0}):
            before=self.snapshot()
            with self.subTest(changes=repr(changes)[:60]),self.assertRaises(ContractError):self.update(version,changes)
            self.assertEqual(before,self.snapshot());self.assertEqual(self.provider.timeout,10)
        self.update(version,{'embedding_timeout':3})
        before=self.snapshot()
        with self.assertRaises(IdempotencyConflict):self.update(version,{'embedding_timeout':4})
        self.assertEqual(before,self.snapshot());self.assertEqual(self.provider.timeout,3)
    def test_requires_principal_scope_owner_and_does_not_stage(self):
        with self.assertRaises(PermissionError):self.service.dispatch('engine_settings_read',{})
        from dataclasses import replace
        with self.assertRaises(PermissionError):self.service.dispatch('engine_settings_read',{},principal=replace(self.principals['admin'],workspace='foreign'))
        self.service.research.vector_provider=None
        state=self.read();self.assertFalse(state['can_update'])
        before=self.snapshot()
        with self.assertRaises(ContractError):self.update(state['version'],{'embedding_timeout':2})
        self.assertEqual(before,self.snapshot());self.assertFalse(self.read()['staged'])
    def test_audit_failure_rolls_back_and_concurrent_cas_one_winner(self):
        version=self.read()['version'];before=self.snapshot()
        original=self.store.audit_event
        def fail(*a,**kw):original(*a,**kw);raise RuntimeError('synthetic audit failure')
        with patch.object(self.store,'audit_event',side_effect=fail),self.assertRaises(RuntimeError):self.update(version,{'embedding_timeout':2})
        self.assertEqual(before,self.snapshot());self.assertEqual(self.provider.timeout,10);self.assertEqual(version,self.read()['version'])
        barrier=threading.Barrier(2)
        def attempt(value):
            barrier.wait(timeout=5)
            try:self.update(version,{'embedding_timeout':value});return 'applied'
            except IdempotencyConflict:return 'stale'
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(attempt,v) for v in (2,3)]
            self.assertCountEqual([f.result(timeout=20) for f in futures],['applied','stale'])
        self.assertEqual(len(self.store.audit_list(operation='engine_settings_update')),1)
    def test_restart_and_external_change_invalidate_version(self):
        old=self.read()['version'];self.provider.timeout=5
        with self.assertRaises(IdempotencyConflict):self.update(old,{'embedding_timeout':2})
        old=self.read()['version']
        from palimpsest.admin_settings import EngineSettings
        self.service.engine_settings=EngineSettings(self.service)
        with self.assertRaises(IdempotencyConflict):self.update(old,{'embedding_timeout':2})
    def test_readonly_outer_transaction_and_actor_injection_refuse_without_change(self):
        state=self.read();before=self.snapshot()
        with patch.object(self.store,'read_only',True):
            self.assertFalse(self.read()['can_update'])
            with self.assertRaises(PermissionError):self.update(state['version'],{'embedding_timeout':2})
        with self.store.transaction(),self.assertRaises(ContractError):
            self.update(state['version'],{'embedding_timeout':2})
        with self.assertRaises(ContractError):
            self.service.dispatch('engine_settings_update',{'expected_version':state['version'],
                'changes':{'embedding_timeout':2},'actor':'untrusted'},principal=self.principals['admin'])
        self.assertEqual(before,self.snapshot());self.assertEqual(self.provider.timeout,10)
    def test_admin_code_exclusive_creation_preserves_existing_files(self):
        backend=Backend('http://127.0.0.1:9','synthetic-not-contacted')
        code=Path(self.tmp.name)/'existing-code';code.write_text('operator-owned-marker')
        with self.assertRaises(ValueError):
            Viewer(0,backend,code,admin_backend=backend,admin_code_file=code)
        self.assertEqual(code.read_text(),'operator-owned-marker')
        with self.assertRaises(FileExistsError):
            Viewer(0,backend,Path(self.tmp.name)/'new-code',admin_backend=backend,admin_code_file=code)
        self.assertEqual(code.read_text(),'operator-owned-marker')
    def start(self,server):
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def cleanup():
            server.shutdown();server.server_close();thread.join(5);self.assertFalse(thread.is_alive())
        self.addCleanup(cleanup)
        return server
    def test_real_authenticated_dashboard_readonly_separate_admin_apply_readback(self):
        handler=type('FixtureAPI',(APIHandler,),{'service':self.service,'security':self.service.security})
        engine=self.start(ThreadingHTTPServer(('127.0.0.1',0),handler))
        origin='http://127.0.0.1:'+str(engine.server_port)
        # Even an admin-backed existing viewer must not acquire write capability
        # until the separate local admin login succeeds.
        ui=self.start(Viewer(0,Backend(origin,self.tokens['admin']),Path(self.tmp.name)/'viewer-code',
            admin_backend=Backend(origin,self.tokens['admin']),admin_code_file=Path(self.tmp.name)/'admin-code'))
        base='http://127.0.0.1:'+str(ui.server_port)
        client=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        def post(path,body):
            req=urllib.request.Request(base+path,data=json.dumps(body).encode(),headers={'Content-Type':'application/json','X-Palimpsest-UI':'1'})
            try:r=client.open(req,timeout=10)
            except urllib.error.HTTPError as exc:r=exc
            with closing(r):return r.code,json.load(r)
        self.assertEqual(post('/api/settings',{})[0],401)
        self.assertEqual(post('/api/login',{'code':ui.code})[0],200)
        status,state=post('/api/settings',{});self.assertEqual(status,200);self.assertFalse(state['can_update'])
        self.assertFalse(state['dashboard_admin_active'])
        self.assertEqual(state['dashboard_admin_state'],'read_only')
        self.assertEqual(state['management_authentication'],'local_code')
        self.assertNotIn('management_login_url',state)
        browser_settings=json.dumps(state)
        for secret in ('SYNTHETIC_HIDDEN_SECRET','SYNTHETIC_HIDDEN_MODEL','127.0.0.1:9','api_key'):
            self.assertNotIn(secret,browser_settings)
        payload={'expected_version':state['version'],'changes':{'embedding_timeout':4}}
        before=self.snapshot()
        self.assertEqual(post('/api/settings-update',payload)[0],403);self.assertEqual(before,self.snapshot())
        self.assertEqual(post('/api/admin-login',{'code':'not-admin'})[0],403)
        self.assertEqual(post('/api/admin-login',{'code':ui.admin_code})[0],200)
        self.assertTrue(post('/api/settings',{})[1]['can_update'])
        self.assertTrue(post('/api/settings',{})[1]['dashboard_admin_active'])
        self.assertEqual(post('/api/settings',{})[1]['dashboard_admin_state'],'authorized')
        status,result=post('/api/settings-update',payload);self.assertEqual(status,200);self.assertEqual(result['outcome'],'applied')
        self.assertEqual(post('/api/settings',{})[1]['version'],result['version']);self.assertEqual(self.provider.timeout,4)
        before=self.snapshot();self.assertEqual(post('/api/settings-update',payload)[0],409);self.assertEqual(before,self.snapshot())
        invalid={'expected_version':result['version'],'changes':{'embedding_timeout':False}}
        self.assertEqual(post('/api/settings-update',invalid)[0],400);self.assertEqual(before,self.snapshot())
        # Privileged HTTP auth still refuses a read-only engine credential even
        # if an operator mis-provisions it as the dashboard admin backend.
        ui.admin_backend=Backend(origin,self.tokens['agent'])
        state=post('/api/settings',{})[1]
        self.assertFalse(state['can_update'])
        self.assertTrue(state['dashboard_admin_active'], 'viewer login does not grant engine tuning permission')
        invalid['changes']={'embedding_timeout':5}
        self.assertEqual(post('/api/settings-update',invalid)[0],403);self.assertEqual(before,self.snapshot())
        # Expiry is reported separately; SSO management uses only the safe local route.
        import time
        from types import SimpleNamespace
        with ui.lock:
            ui.admin_sessions={key:time.monotonic()-1 for key in ui.admin_sessions}
        ui.oidc=SimpleNamespace(config={'management_groups':['synthetic-admins']})
        expired=post('/api/settings',{})[1]
        self.assertEqual(expired['dashboard_admin_state'],'expired')
        self.assertFalse(expired['dashboard_admin_active'])
        self.assertEqual(expired['management_authentication'],'sso')
        self.assertEqual(expired['management_login_url'],'/auth/login')
        self.assertEqual(post('/api/settings-update',invalid)[0],403)
        self.assertEqual(before,self.snapshot())
        ui.oidc=None
        self.assertEqual(post('/api/logout',{})[0],200)
        self.assertEqual(post('/api/login',{'code':ui.code})[0],200)
        self.assertFalse(post('/api/settings',{})[1]['can_update'])
        self.assertFalse(post('/api/settings',{})[1]['dashboard_admin_active'])

if __name__=='__main__':unittest.main()
