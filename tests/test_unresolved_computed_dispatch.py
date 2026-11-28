"""Hash-grounded syntax observations, not runtime resolution explanations."""
import asyncio
import importlib.util
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests import test_unresolved_parser_semantics as corpus


@unittest.skipUnless(importlib.util.find_spec('tree_sitter_javascript'),
                     'optional code extra not installed')
class ComputedDispatchTests(unittest.TestCase):
    setUp = corpus.UnresolvedParserSemanticsTests.setUp
    overview = corpus.UnresolvedParserSemanticsTests.overview

    def test_public_overview_identifies_only_fresh_computed_call(self):
        out = self.overview()
        diagnostic = out['graph']['unresolved_diagnostics']
        samples = [s for g in diagnostic['categories'] for s in g['samples']]
        computed = [s for s in samples if s['category'] == 'dynamic_dispatch']
        self.assertEqual([s['target_name'] for s in computed], ['obj[key]'])
        self.assertEqual(computed[0]['citation']['file_path'], 'client.js')
        self.assertEqual(computed[0]['citation']['line'], 5)
        self.assertFalse(diagnostic['full_resolution_claim'])
        self.assertEqual([s['category'] for s in samples if s['target_name'] == 'missing'],
                         ['unclassified'])
        self.assertEqual([s['category'] for s in samples if s['target_name'] == 'external-pkg'],
                         ['unclassified'])
        self.assertEqual(diagnostic, self.overview()['graph']['unresolved_diagnostics'])
        (self.repo / 'client.js').write_text(corpus.CORPUS['client.js'] + '// stale\n')
        stale = self.overview()['graph']['unresolved_diagnostics']
        sample = next(s for g in stale['categories'] for s in g['samples']
                      if s['target_name'] == 'obj[key]')
        self.assertEqual(sample['category'], 'unclassified')
        self.assertIsNone(sample['citation'])

    def test_syntax_controls_abstain_without_partial_or_spelling_inference(self):
        from palimpsest.unresolved_syntax import computed_calls
        data = b'function run(obj, key) { obj[key](); obj.method(); }'
        deadline = time.monotonic() + 5
        self.assertEqual(computed_calls(data, 'x.js', 'javascript', deadline=deadline),
                         {(1, 'obj[key]')})
        for text in (b'// obj[key]()\nplain();', b'const text = "obj[key]()";',
                     b'function broken( { obj[key]();'):
            self.assertEqual(computed_calls(text, 'x.js', 'javascript', deadline=deadline), set())
        self.assertEqual(computed_calls(data, 'x.py', 'python', deadline=deadline), set())
        self.assertEqual(computed_calls(data, 'x.js', 'javascript', deadline=0), set())
        with patch('palimpsest.unresolved_syntax.time.monotonic', side_effect=[0, 10]):
            self.assertEqual(computed_calls(data, 'x.js', 'javascript', deadline=5), set())
        with patch('palimpsest.unresolved_syntax.MAX_SYNTAX_BYTES', len(data) - 1):
            self.assertEqual(computed_calls(data, 'x.js', 'javascript', deadline=deadline), set())
        with patch('palimpsest.unresolved_syntax.MAX_SYNTAX_NODES', 2):
            self.assertEqual(computed_calls(data, 'x.js', 'javascript', deadline=deadline), set())
        with patch('palimpsest.unresolved_syntax.importlib.import_module', side_effect=ImportError):
            self.assertEqual(computed_calls(data, 'x.js', 'javascript', deadline=deadline), set())

    def test_public_inventory_retains_no_write_read_count_budget_and_scope_fences(self):
        with self.svc.store.read_connection() as db:
            before = db.execute('SELECT count(*) FROM memories').fetchone()[0]
        read = self.svc.code_index._read_source
        with patch.object(self.svc.code_index, '_read_source', wraps=read) as seen:
            out = self.svc.dispatch('code_project_overview',
                                    {'repository': str(self.repo), 'limit': 1, 'max_bytes': 1500})
        self.assertEqual(seen.call_count, 1)
        self.assertLessEqual(len(json.dumps(out).encode()), 1500)
        with self.svc.store.read_connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], before)
        foreign = corpus.Service(corpus.Store(self.db, namespace='foreign', workspace='elsewhere'))
        with self.assertRaisesRegex(ValueError, 'explicitly indexed'):
            foreign.dispatch('code_project_overview', {'repository': str(self.repo)})
        with patch('palimpsest.project_overview.MAX_SYNTAX_BYTES', 1):
            diagnostic = self.overview()['graph']['unresolved_diagnostics']
        self.assertNotIn('dynamic_dispatch', [g['category'] for g in diagnostic['categories']])

    def test_actual_authenticated_http_returns_computed_observation_and_refuses_scope(self):
        from adapters.global_http import serve
        server = serve(Path(self.tmp.name) / 'http.db', '127.0.0.1', 0, 'fixture-credential')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}/v1/dispatch'
        def call(operation, args, authenticated=True):
            headers = {'Content-Type': 'application/json'}
            if authenticated:
                headers['Authorization'] = 'Bearer fixture-credential'
            with urlopen(Request(url, data=json.dumps({'operation': operation, 'args': args}).encode(),
                                 headers=headers), timeout=10) as response:
                return json.loads(response.read())['result']
        with self.assertRaises(HTTPError) as error:
            call('code_project_overview', {'repository': str(self.repo)}, False)
        self.assertEqual(error.exception.code, 401)
        error.exception.close()
        call('code_index_repository', {'path': str(self.repo)})
        out = call('code_project_overview', {'repository': str(self.repo), 'max_bytes': 50000})
        self.assertEqual(out['graph'], self.overview()['graph'])
        with self.assertRaises(HTTPError) as error:
            call('code_project_overview', {'repository': str(self.repo), 'namespace': 'foreign'})
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    @unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP extra')
    def test_real_stdio_mcp_discovers_and_returns_computed_observation(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        async def run():
            env = {k: os.environ[k] for k in ('LD_LIBRARY_PATH',) if k in os.environ}
            server = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).parents[1] / 'adapters/palimpsest_mcp.py'),
                      '--db', str(Path(self.tmp.name) / 'mcp.db')], env=env)
            async with stdio_client(server) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    overview = next(t for t in tools.tools if t.name == 'code_project_overview')
                    self.assertTrue(overview.annotations.readOnlyHint)
                    result = await session.call_tool('code_index_repository', {'path': str(self.repo)})
                    self.assertFalse(result.isError)
                    result = await session.call_tool('code_project_overview',
                        {'repository': str(self.repo), 'max_bytes': 50000})
                    self.assertFalse(result.isError)
                    self.assertEqual(json.loads(result.content[0].text)['graph'], self.overview()['graph'])
        asyncio.run(asyncio.wait_for(run(), 30))

    @unittest.skipUnless(importlib.util.find_spec('tree_sitter_typescript'),
                         'optional TypeScript grammar')
    def test_typescript_and_tsx_use_actual_installed_grammars(self):
        from palimpsest.unresolved_syntax import computed_calls
        data = 'const label = "é";\nfunction run(obj: any, key: string) { obj[key](); }'.encode()
        for path in ('x.ts', 'x.tsx'):
            with self.subTest(path=path):
                self.assertEqual(computed_calls(data, path, 'typescript',
                                 deadline=time.monotonic() + 5), {(2, 'obj[key]')})
