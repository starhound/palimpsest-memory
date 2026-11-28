"""Actual browser proxy -> authenticated HTTP -> scoped project inventory."""
import contextlib
import http.cookiejar
import io
import json
from pathlib import Path
import threading
import unittest
import urllib.error
import urllib.request
from adapters.global_http import serve
from adapters.local_ui import Backend, Viewer
from tests import test_coding_tools


class ProjectViewerTests(unittest.TestCase):
    setUp = test_coding_tools.CodingToolsTests.setUp

    def test_alias_only_proxy_returns_fresh_citations_and_withholds_stale_file(self):
        engine = serve(Path(self.tmp.name)/'http.db', '127.0.0.1', 0, 'fixture-token')
        thread = threading.Thread(target=engine.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(engine.server_close)
        self.addCleanup(lambda: thread.join(3))
        self.addCleanup(engine.shutdown)
        backend = Backend('http://127.0.0.1:'+str(engine.server_port), 'fixture-token')
        # Explicit trusted operator setup, not a browser-controlled indexing route.
        backend._call('code_index_repository', {'path':str(self.repo)})
        with Viewer(0, backend, Path(self.tmp.name)/'login', projects={'demo':str(self.repo)}) as viewer:
            worker = threading.Thread(target=viewer.serve_forever, daemon=True)
            worker.start()
            client = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            def call(path, body):
                req = urllib.request.Request('http://127.0.0.1:'+str(viewer.server_port)+path,
                    data=json.dumps(body).encode(), headers={'Content-Type':'application/json', 'X-Palimpsest-UI':'1'})
                try:
                    response = client.open(req, timeout=5)
                except urllib.error.HTTPError as exc:
                    response = exc
                with response:
                    return response.status, json.load(response)
            try:
                self.assertEqual(call('/api/projects', {})[0], 401)
                self.assertEqual(call('/api/project', {'project':'demo'})[0], 401)
                self.assertEqual(call('/api/login', {'code':viewer.code})[0], 200)
                status, listing = call('/api/projects', {})
                self.assertEqual(status, 200)
                self.assertEqual(listing, {'projects':['demo']})
                status, out = call('/api/project', {'project':'demo'})
                self.assertEqual(status, 200)
                self.assertEqual(out['indexed_counts']['files'], 2)
                self.assertEqual([x['file_path'] for x in out['modules']], ['app.py','test_app.py'])
                self.assertFalse(out['freshness']['exhaustive'])
                (self.repo/'app.py').write_text('def changed(): return 2\n')
                status, stale = call('/api/project', {'project':'demo'})
                self.assertEqual(status, 200)
                self.assertEqual(stale['freshness']['stale_sampled_files'], 1)
                self.assertTrue(stale['truncated'])
                self.assertEqual([x['file_path'] for x in stale['modules']], ['test_app.py'])
                for body in ({'repository':str(self.repo)}, {'project':str(self.repo)}, {'project':'../demo'},
                             {'project':'unknown'}, {'project':'demo','workspace':'foreign'},
                             {'project':'demo','operation':'code_refresh'}, {'project':'demo','max_bytes':50000}):
                    with self.subTest(body=body):
                        self.assertEqual(call('/api/project', body)[0], 400)
                self.assertEqual(call('/api/projects', {'path':str(self.repo)})[0], 400)
                viewer.projects['unindexed']=str(self.repo/'unindexed')
                status, refused=call('/api/project', {'project':'unindexed'})
                self.assertEqual(status, 503)
                self.assertEqual(refused, {'error':'project unavailable; no overview loaded'})
                from unittest.mock import patch
                with patch.object(backend, 'read', side_effect=RuntimeError('SENSITIVE_INTERNAL_PATH_OR_TOKEN')):
                    status, refused=call('/api/project', {'project':'demo'})
                self.assertEqual(status, 503)
                self.assertNotIn('SENSITIVE', json.dumps(refused))
                viewer.projects.clear()
                self.assertEqual(call('/api/projects', {})[1], {'projects':[]})
                self.assertEqual(call('/api/logout', {})[0], 200)
                self.assertEqual(call('/api/project', {'project':'demo'})[0], 401)
            finally:
                viewer.shutdown()
                worker.join(3)

    def test_cli_accepts_only_bounded_operator_aliases_and_absolute_paths(self):
        from unittest.mock import MagicMock, patch
        from adapters import local_ui
        server=MagicMock()
        with patch('sys.argv', ['palimpsest-ui', '--repository', 'demo='+str(self.repo)]), \
                patch.dict('os.environ', {'PALIMPSEST_TOKEN':'fixture-token'}), \
                patch.object(local_ui, 'Viewer', return_value=server) as viewer:
            local_ui.main()
        self.assertEqual(viewer.call_args.kwargs['projects'], {'demo':str(self.repo)})
        for entries in (['../demo='+str(self.repo)], ['demo=relative'], ['demo='+str(self.repo)]*2,
                        ['demo'], ['x='+str(self.repo)]*51):
            with self.subTest(entries=entries), patch('sys.argv', ['palimpsest-ui']+[
                    x for entry in entries for x in ('--repository', entry)]), \
                    patch.dict('os.environ', {'PALIMPSEST_TOKEN':'fixture-token'}), \
                    patch.object(local_ui, 'Viewer') as viewer, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    local_ui.main()
                self.assertEqual(error.exception.code, 2)
                viewer.assert_not_called()
