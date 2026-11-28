"""Exact relative import absence is an observation, never runtime resolution proof."""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests import test_unresolved_parser_semantics as corpus


@unittest.skipUnless(importlib.util.find_spec('tree_sitter_javascript'), 'optional JS grammar')
class MissingImportTests(unittest.TestCase):
    setUp = corpus.UnresolvedParserSemanticsTests.setUp
    overview = corpus.UnresolvedParserSemanticsTests.overview

    def install_import(self, text='import value from "./absent.js";\n'):
        (self.repo / 'client.js').write_text(text)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})

    def samples(self):
        return [s for g in self.overview()['graph']['unresolved_diagnostics']['categories']
                for s in g['samples']]

    def test_public_overview_proves_exact_import_path_absence(self):
        self.install_import()
        missing = [s for s in self.samples() if s['category'] == 'missing_file']
        self.assertEqual([s['target_name'] for s in missing], ['./absent.js'])
        self.assertEqual(missing[0]['missing_path'], 'absent.js')
        self.assertEqual(missing[0]['citation']['file_path'], 'client.js')
        self.assertEqual(missing[0]['citation']['line'], 1)
        self.assertTrue(missing[0]['citation']['grounded'])
        self.assertFalse(self.overview()['graph']['unresolved_diagnostics']['full_resolution_claim'])

    def test_present_symlink_unsafe_stale_and_unsampled_imports_abstain(self):
        self.install_import()
        absent = self.repo / 'absent.js'
        absent.write_text('export default 1;\n')
        self.assertNotIn('missing_file', [s['category'] for s in self.samples()])
        absent.unlink()
        absent.symlink_to(self.repo / 'not-there.js')
        self.assertNotIn('missing_file', [s['category'] for s in self.samples()])
        absent.unlink()
        (self.repo / 'client.js').write_text('// changed\nimport value from "./absent.js";\n')
        self.assertNotIn('missing_file', [s['category'] for s in self.samples()])
        for specifier in ('../outside.js', './absent', './a/../absent.js',
                          './a//absent.js', 'external-pkg', '/absolute.js', '#alias.js'):
            with self.subTest(specifier=specifier):
                self.install_import(f'import value from "{specifier}";\n')
                self.assertNotIn('missing_file', [s['category'] for s in self.samples()])
        self.install_import()
        with patch('palimpsest.project_overview.MAX_SYNTAX_BYTES', 1):
            self.assertNotIn('missing_file', [s['category'] for s in self.samples()])
        with patch('palimpsest.project_overview.exact_import_missing', return_value=None):
            self.assertNotIn('missing_file', [s['category'] for s in self.samples()])
        out = self.svc.dispatch('code_project_overview',
                                {'repository': str(self.repo), 'limit': 1, 'max_bytes': 1500})
        self.assertLessEqual(len(json.dumps(out).encode()), 1500)

    def test_no_follow_probe_bounds_and_unknown_failures(self):
        from palimpsest.unresolved_syntax import (
            exact_import_missing,
            syntax_observations,
        )

        deadline = time.monotonic() + 5
        def probe(target='./nested/absent.js', root=None):
            return exact_import_missing(str(root or self.repo), 'client.js', target, deadline=deadline)
        self.assertEqual(probe(), 'nested/absent.js')
        (self.repo / 'nested').symlink_to(self.repo / 'elsewhere', target_is_directory=True)
        self.assertIsNone(probe())
        (self.repo / 'nested').unlink()
        (self.repo / 'nested').write_text('not a directory')
        self.assertIsNone(probe())
        self.assertIsNone(probe(root=self.repo / 'missing-root'))
        for target in ('../escape.js', './' + 'x/' * 17 + 'y.js', './' + 'x' * 513 + '.js'):
            self.assertIsNone(probe(target))
        self.assertIsNone(exact_import_missing(str(self.repo), 'client.js', './absent.js', deadline=0))
        with patch('palimpsest.unresolved_syntax.os.stat', side_effect=PermissionError):
            self.assertIsNone(probe('./absent.js'))
        for data in (b'// import x from "./absent.js";',
                     b'const text = `import x from "./absent.js";`;',
                     b'import x from "./absent.js"; function broken( {',
                     b'import x from "./ab\\sent.js";'):
            self.assertEqual(syntax_observations(data, 'x.js', 'javascript', deadline=deadline)[1], set())

    def test_probe_count_is_bounded_and_inventory_does_not_write_memory(self):
        self.install_import(''.join(f'import x{i} from "./absent{i}.js";\n' for i in range(40)))
        from palimpsest.unresolved_syntax import exact_import_missing
        with self.svc.store.read_connection() as db:
            before = db.execute('SELECT count(*) FROM memories').fetchone()[0]
        with patch('palimpsest.project_overview.exact_import_missing', wraps=exact_import_missing) as probe:
            self.overview()
        self.assertEqual(probe.call_count, 32)
        with self.svc.store.read_connection() as db:
            self.assertEqual(before, db.execute('SELECT count(*) FROM memories').fetchone()[0])
        foreign = corpus.Service(corpus.Store(self.db, namespace='foreign', workspace='elsewhere'))
        with self.assertRaisesRegex(ValueError, 'explicitly indexed'):
            foreign.dispatch('code_project_overview', {'repository': str(self.repo)})

    def test_real_cli_returns_nonempty_missing_file_observation(self):
        self.install_import()
        result = subprocess.run([sys.executable, '-m', 'palimpsest.cli', '--db', str(self.db),
            'code_project_overview', str(self.repo), '--max-bytes', '50000'],
            capture_output=True, text=True, timeout=15, env=dict(os.environ, PYTHONPATH=str(Path.cwd())))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['graph'], self.overview()['graph'])
        self.assertIn('missing_file', [s['category'] for s in self.samples()])

    def test_actual_authenticated_http_returns_missing_import_and_refuses_scope(self):
        from adapters.global_http import serve
        self.install_import()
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
        self.assertEqual(call('code_project_overview', {'repository': str(self.repo), 'max_bytes': 50000})['graph'],
                         self.overview()['graph'])
        with self.assertRaises(HTTPError) as error:
            call('code_project_overview', {'repository': str(self.repo), 'namespace': 'foreign'})
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    @unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP extra')
    def test_real_stdio_mcp_discovers_and_returns_missing_import(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        self.install_import()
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
