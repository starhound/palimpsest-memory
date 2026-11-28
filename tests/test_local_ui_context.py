"""Real authenticated project-context proxy, with disposable Git and SQLite."""
import contextlib
import http.cookiejar
import json
from pathlib import Path
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch
from adapters.global_http import serve
from adapters.local_ui import Backend, Viewer
from tests import test_coding_tools


class ProjectContextTests(unittest.TestCase):
    setUp = test_coding_tools.CodingToolsTests.setUp

    @contextlib.contextmanager
    def client(self):
        engine = serve(Path(self.tmp.name)/'context.db', '127.0.0.1', 0, 'fixture-token')
        thread = threading.Thread(target=engine.serve_forever, daemon=True)
        thread.start()
        backend = Backend('http://127.0.0.1:'+str(engine.server_port), 'fixture-token')
        backend._call('code_index_repository', {'path':str(self.repo)})
        try:
            with Viewer(0, backend, Path(self.tmp.name)/'code', projects={'demo':str(self.repo)}) as viewer:
                worker = threading.Thread(target=viewer.serve_forever, daemon=True)
                worker.start()
                client = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                def call(body, path='/api/project-context'):
                    req = urllib.request.Request('http://127.0.0.1:'+str(viewer.server_port)+path,
                        data=json.dumps(body).encode(), headers={'Content-Type':'application/json', 'X-Palimpsest-UI':'1'})
                    try:
                        response = client.open(req, timeout=5)
                    except urllib.error.HTTPError as exc:
                        response = exc
                    with response:
                        return response.status, json.load(response)
                try:
                    yield call, viewer, backend, engine
                finally:
                    viewer.shutdown()
                    worker.join(3)
        finally:
            engine.shutdown()
            thread.join(3)
            engine.server_close()

    def test_alias_task_returns_bounded_grounded_context_without_path_selection(self):
        with self.client() as (call, viewer, backend, engine):
            body = {'project':'demo', 'task':'greet'}
            self.assertEqual(call(body)[0], 401)
            self.assertEqual(call({'code':viewer.code}, '/api/login')[0], 200)
            status, out = call(body)
            self.assertEqual(status, 200)
            self.assertEqual(out['version'], 'coding-context-v1')
            self.assertTrue(any(e['file_path']=='app.py' and e['grounded'] for e in out['evidence']))
            self.assertTrue(out['test_evidence'])
            self.assertFalse(out['freshness']['exhaustive'])
            self.assertLessEqual(len(json.dumps(out).encode()), 6000)
            self.assertEqual(call({'project':'demo','task':'unrelatedQuasar'})[1]['evidence'], [])
            for invalid in ({'project':str(self.repo),'task':'greet'}, {'project':'unknown','task':'greet'},
                            {'project':'demo','task':''}, {'project':'demo','task':'x'*201},
                            {'project':'demo','task':[]}, {**body,'repository':'/etc'},
                            {**body,'workspace':'foreign'}, {**body,'max_bytes':50000},
                            {**body,'operation':'code_refresh'}):
                with self.subTest(invalid=invalid):
                    self.assertEqual(call(invalid)[0], 400)
            with patch.object(backend, 'read', side_effect=RuntimeError('SENSITIVE_INTERNAL_VALUE')):
                status, refused = call(body)
            self.assertEqual(status, 503)
            self.assertEqual(refused, {'error':'project context unavailable; no evidence loaded'})
            self.assertEqual(call({}, '/api/logout')[0], 200)
            self.assertEqual(call(body)[0], 401)

    def test_authenticated_context_never_refreshes_even_when_legacy_policy_is_enabled(self):
        with self.client() as (call, viewer, backend, engine):
            call({'code':viewer.code}, '/api/login')
            before=backend.read('code_project_overview', {'repository':str(self.repo)})
            (self.repo/'app.py').write_text('def newly_changed(): return 42\n')
            with patch.dict('os.environ', {'PALIMPSEST_CODE_AUTO_REFRESH':'1'}):
                status, out=call({'project':'demo','task':'newly_changed'})
            self.assertEqual(status, 200)
            self.assertEqual(out['evidence'], [])
            self.assertEqual(out['freshness']['policy'], 'explicit_refresh')
            after=backend.read('code_project_overview', {'repository':str(self.repo)})
            self.assertEqual(after['indexed_counts'], before['indexed_counts'])
            self.assertEqual(after['freshness']['stale_sampled_files'], 1)
            self.assertNotIn('app.py', [e['file_path'] for e in after['modules']])
            backend._call('code_refresh', {'repository':str(self.repo)})
            self.assertTrue(call({'project':'demo','task':'newly_changed'})[1]['evidence'])
