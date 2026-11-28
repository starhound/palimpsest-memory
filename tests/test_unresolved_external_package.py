"""Declared packages need fresh importer AND manifest evidence; never loader proof."""
import asyncio
import hashlib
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
class ExternalPackageTests(unittest.TestCase):
    setUp = corpus.UnresolvedParserSemanticsTests.setUp
    overview = corpus.UnresolvedParserSemanticsTests.overview

    def install_package(self, target='external-pkg', manifest=None):
        manifest = {'dependencies': {'external-pkg': '^1.0.0'}} if manifest is None else manifest
        (self.repo / 'package.json').write_text(json.dumps(manifest))
        (self.repo / 'client.js').write_text(f'import value from "{target}";\nvalue();\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'package.json'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})

    def external(self):
        return [s for g in self.overview()['graph']['unresolved_diagnostics']['categories']
                for s in g['samples'] if s['category'] == 'external_package']

    def test_public_overview_joins_static_import_to_fresh_dependency_declaration(self):
        self.install_package()
        matches = self.external()
        self.assertEqual([s['target_name'] for s in matches], ['external-pkg'])
        item = matches[0]
        self.assertEqual(item['package_name'], 'external-pkg')
        self.assertEqual(item['dependency_section'], 'dependencies')
        self.assertEqual(item['citation']['file_path'], 'client.js')
        self.assertEqual(item['citation']['line'], 1)
        evidence = item['declaration_citation']
        self.assertEqual(evidence['file_path'], 'package.json')
        self.assertTrue(evidence['grounded'])
        self.assertEqual(evidence['content_hash'], hashlib.sha256((self.repo / 'package.json').read_bytes()).hexdigest())
        self.assertFalse(self.overview()['graph']['unresolved_diagnostics']['full_resolution_claim'])

    def test_same_line_identifier_collision_abstains_instead_of_relabeling_call(self):
        self.install_package(target='pkg', manifest={'dependencies': {'pkg': '1.0.0'}})
        (self.repo / 'client.js').write_text('import value from "pkg"; pkg();\n')
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        self.assertEqual(self.external(), [])

    def test_conflicting_cross_section_dependency_declarations_abstain(self):
        self.install_package(manifest={'dependencies': {'external-pkg': '^1.0.0'},
                                       'optionalDependencies': {'external-pkg': 'file:../local'}})
        self.assertEqual(self.external(), [])

    def samples(self):
        return [s for g in self.overview()['graph']['unresolved_diagnostics']['categories']
                for s in g['samples']]

    def test_both_sources_must_remain_hash_current_and_authorized(self):
        self.install_package()
        self.assertEqual(len(self.external()), 1)
        manifest = self.repo / 'package.json'
        original = manifest.read_bytes()
        manifest.write_bytes(original + b' ')
        self.assertEqual(self.external(), [])
        manifest.write_bytes(original)
        (self.repo / 'client.js').write_text('// changed\nimport value from "external-pkg";\n')
        self.assertEqual(self.external(), [])
        foreign = corpus.Service(corpus.Store(self.db, namespace='foreign', workspace='elsewhere'))
        with self.assertRaisesRegex(ValueError, 'explicitly indexed'):
            foreign.dispatch('code_project_overview', {'repository': str(self.repo)})
        self.install_package()
        manifest.unlink()
        manifest.symlink_to(self.repo / 'not-there.json')
        self.assertEqual(self.external(), [])

    def test_root_manifest_binding_is_not_guessed_from_spelling_or_nested_context(self):
        for target, manifest in (
            ('not-declared', {'dependencies': {'external-pkg': '^1.0.0'}}),
            ('./external-pkg.js', {'dependencies': {'external-pkg': '^1.0.0'}}),
            ('#external-pkg', {'dependencies': {'external-pkg': '^1.0.0'}}),
            ('external-pkg', {'dependencies': {'external-pkg': 'workspace:*'}}),
            ('external-pkg', {'dependencies': {'external-pkg': 'file:../local'}}),
            ('external-pkg', {'name': 'external-pkg', 'dependencies': {'external-pkg': '^1.0.0'}}),
        ):
            with self.subTest(target=target, manifest=manifest):
                self.install_package(target, manifest)
                self.assertEqual(self.external(), [])
        self.install_package()
        (self.repo / 'nested').mkdir()
        (self.repo / 'nested/client.js').write_text((self.repo / 'client.js').read_text())
        (self.repo / 'client.js').write_text('// root has no import\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'nested/client.js'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        self.assertEqual(self.external(), [])

    def test_scoped_subpaths_and_all_declared_sections_are_observations_not_calls(self):
        for section in ('dependencies', 'devDependencies', 'peerDependencies', 'optionalDependencies'):
            with self.subTest(section=section):
                self.install_package('@scope/pkg/subpath', {section: {'@scope/pkg': '~1.2.3'}})
                matches = self.external()
                self.assertEqual([s['target_name'] for s in matches], ['@scope/pkg/subpath'])
                self.assertEqual(matches[0]['package_name'], '@scope/pkg')
                self.assertEqual(matches[0]['dependency_section'], section)
                self.assertNotIn('value', [s['target_name'] for s in matches])

    def test_invalid_unknown_overbudget_and_deadline_observations_abstain(self):
        from palimpsest.unresolved_syntax import (
            declared_packages,
            package_name,
            syntax_details,
        )
        for target in ('a//b', '@scope', '@scope/pkg/../x', 'node:fs', 'https://example.invalid/x',
                       'pkg/'+ 'x/' * 17, 'pkg/'+ 'x' * 513, './pkg', '/pkg', 'Pkg', 'pkg\\x'):
            self.assertIsNone(package_name(target), target)
        valid = b'{"dependencies":{"external-pkg":"1.0.0"}}'
        for data in (b'[]', b'{', b'{"dependencies":[]}',
                     b'{"dependencies":{"external-pkg":"1.0.0","external-pkg":"2.0.0"}}',
                     valid+b' '*16384):
            self.assertEqual(declared_packages(data, deadline=time.monotonic()+2), {})
        self.assertEqual(declared_packages(valid, deadline=0), {})
        for data in (b'// import value from "external-pkg";',
                     b'const s = `import value from "external-pkg";`;',
                     b'import value from "external-pkg"; function broken( {',
                     b'import value from "external\\-pkg";'):
            self.assertEqual(syntax_details(data, 'client.js', 'javascript', deadline=time.monotonic()+2)[2], set())
        self.install_package()
        with patch('palimpsest.project_overview.MAX_SYNTAX_BYTES', 1):
            self.assertEqual(self.external(), [])
        with patch('palimpsest.unresolved_syntax.importlib.import_module', side_effect=ImportError):
            self.assertEqual(self.external(), [])
        out = self.svc.dispatch('code_project_overview', {'repository': str(self.repo), 'max_bytes': 1500})
        self.assertLessEqual(len(json.dumps(out).encode()), 1500)
        with self.svc.store.read_connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], 0)

    def test_real_cli_returns_nonempty_external_package_observation(self):
        self.install_package()
        result = subprocess.run([sys.executable, '-m', 'palimpsest.cli', '--db', str(self.db),
            'code_project_overview', str(self.repo), '--max-bytes', '50000'],
            capture_output=True, text=True, timeout=15, env=dict(os.environ, PYTHONPATH=str(Path.cwd())))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['graph'], self.overview()['graph'])
        self.assertIn('external_package', [s['category'] for s in self.samples()])

    def test_actual_authenticated_http_returns_external_package_and_refuses_scope(self):
        from adapters.global_http import serve
        self.install_package()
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
    def test_real_stdio_mcp_discovers_and_returns_external_package(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        self.install_package()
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
