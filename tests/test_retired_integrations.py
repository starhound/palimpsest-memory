"""Contract retirement for the seven former upstream integrations.

CodeGraph, HolographicMemory (HMS), Promptfoo, Langfuse, OpenMemory, Graphiti and
Mem0 were removed in 0.6.0.  These tests pin the shape of that removal: the old
modules, scripts, extras and bridge files are gone; the old operation names are
refused with an explicit versioned error (never 'unknown operation', never a
silent success); the old environment selectors are refused rather than
silently falling back; and no code path on the engine spawns a subprocess or
needs Node, bun, npm, Neo4j or a model API.  Security assertions the old
suites made about candidate-only capture, redaction and consent live on in
tests/test_candidate_capture.py and tests/test_session_handoff.py.
"""
import importlib
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts import operations
from contracts.operations import REGISTRY, RETIRED_OPERATIONS, RetiredOperation, UnknownOperation, describe, resolve, validate
from palimpsest import retired
from palimpsest.retired import RETIREMENTS, RetiredIntegration, check_environment
from palimpsest.domains.operations.service import Service
from palimpsest.store import Store

ROOT = Path(__file__).resolve().parents[1]
REMOVED_MODULES = ('palimpsest.upstream', 'palimpsest.langfuse_tracing', 'palimpsest.openmemory', 'palimpsest.graphiti_graph',
                   'palimpsest.mem0_extractor', 'palimpsest.promptfoo_eval')
REMOVED_FILES = ('palimpsest/upstream_bridge.cjs', 'integrations/upstream-engines.json', 'integrations/node/package.json',
                 'integrations/node/package-lock.json', 'scripts/install_upstream_engines.py', 'scripts/evaluate_promptfoo.py',
                 'scripts/grade_component_value_promptfoo.py', 'evaluation/promptfoo/promptfooconfig.yaml', 'evaluation/promptfoo/provider.py')
RETIRED_ENV = {'PALIMPSEST_MEMORY_BACKEND': 'hms', 'PALIMPSEST_CODE_BACKEND': 'codegraph'}


class RetirementInventoryTests(unittest.TestCase):
    def test_all_seven_integrations_are_inventoried_with_native_replacements(self):
        self.assertEqual(set(RETIREMENTS), {'codegraph', 'hms', 'promptfoo', 'langfuse', 'openmemory', 'graphiti', 'mem0'})
        for key, item in RETIREMENTS.items():
            with self.subTest(integration=key):
                self.assertTrue(item.replacement)
                for op in item.native_operations:
                    self.assertIn(op, REGISTRY, f'{key} advertises a native replacement {op} that is not registered')
        inventory = retired.describe()
        self.assertEqual(inventory['retired_in'], '0.6.0')
        self.assertEqual(set(inventory['operations']), set(RETIRED_OPERATIONS))

    def test_removed_modules_and_files_are_gone(self):
        for name in REMOVED_MODULES:
            with self.subTest(module=name):
                self.assertIsNone(importlib.util.find_spec(name), f'{name} must be removed, not left importable')
        for rel in REMOVED_FILES:
            with self.subTest(file=rel):
                self.assertFalse((ROOT / rel).exists(), f'{rel} must be removed')

    def test_packaging_has_no_upstream_extras_or_bridge_data(self):
        try:
            import tomllib
        except ModuleNotFoundError:
            import tomli as tomllib

        text = (ROOT / 'pyproject.toml').read_text()
        for marker in ('langfuse', 'mem0ai', 'qdrant-client', 'graphiti-core', 'neo4j', '*.cjs', 'promptfoo'):
            self.assertNotIn(marker, text, marker)
        manifest = tomllib.loads(text)
        # The first-party directory index is documentation, not the retired JS bridge.
        packages = manifest['tool']['setuptools']
        self.assertEqual(packages['package-data'].get('integrations', []), ['README.md'])
        self.assertNotIn('integrations.node', packages['packages'])
        self.assertRegex(text, r'(?m)^version = "\d+\.\d+\.\d+"$')

    def test_ci_and_container_do_not_install_upstream_runtimes(self):
        # The Python engine must never acquire a Node, npm, bun or upstream
        # runtime dependency.  First-party OpenClaw plugin tests are the only
        # permitted Node use, and they run from the tagged workflow alone.
        # local-ui.yml is a separate first-party UI lane, not the engine.
        node_pipeline_markers = ('promptfoo', 'npm install', 'npm ci', 'langfuse', 'mem0',
                                 'graphiti_core', 'neo4j', 'bun ')
        for rel in ('.github/workflows/pull-request.yml', 'Dockerfile', 'compose.yaml'):
            text = (ROOT / rel).read_text()
            lowered = text.lower()
            for marker in (*node_pipeline_markers, 'setup-node', 'actions/setup-node@'):
                with self.subTest(file=rel, marker=marker):
                    self.assertNotIn(marker, lowered if marker.islower() else text)
        release = (ROOT / '.github/workflows/release-gates.yml').read_text()
        lowered = release.lower()
        for marker in node_pipeline_markers:
            with self.subTest(file='release-gates.yml', marker=marker):
                self.assertNotIn(marker, lowered)
        # Exactly one pinned Node action may prepare the first-party OpenClaw
        # plugin test runtime.  It installs no packages and does not build the
        # Python engine; the version must satisfy OpenClaw's supported range.
        self.assertEqual(lowered.count('uses: actions/setup-node@'), 1)
        self.assertRegex(release, r'(?m)^      - uses: actions/setup-node@[0-9a-f]{40}  # v4\.4\.0$')
        self.assertEqual(re.findall(r"(?m)^          node-version: '([^']+)'$", release), ['26.12.1'])
        self.assertIn('node --test integrations/openclaw/tests/*.test.js', release)

    def test_engine_source_has_no_upstream_imports_or_subprocess_hot_path(self):
        banned = re.compile(r'^\s*(?:from|import)\s+(?:langfuse|mem0|graphiti_core|neo4j|openai|qdrant_client)\b', re.M)
        spawns = re.compile(r'^\s*(?:from\s+subprocess\s+import|import\s+subprocess)\b|subprocess\.(?:run|Popen|check_output|call)\(', re.M)
        for path in sorted((ROOT / 'palimpsest').rglob('*.py')) + sorted((ROOT / 'adapters').glob('*.py')) + sorted((ROOT / 'contracts').glob('*.py')):
            text = path.read_text()
            with self.subTest(file=path.name):
                self.assertIsNone(banned.search(text), f'{path.name} imports a retired SDK')
                if path.name != 'retired.py':  # the registry names the removed bridge file on purpose
                    self.assertNotIn('upstream_bridge', text)
                self.assertNotIn("'node'", text)
        # Process spawning is only legitimate for local git metadata (code_index.py,
        # coding.py) and installer/CLI helpers, never in retrieval, capture, handoff or tracing.
        for name in ('store.py', 'domains/knowledge/research.py', 'retrieval.py', 'domains/operations/service.py', 'domains/repositories/coding_search.py', 'domains/review/candidate_capture.py',
                     'domains/knowledge/session_handoff.py', 'domains/operations/tracing.py', 'domains/evaluation/contract_benchmark.py', 'domains/lifecycle/retired.py'):
            with self.subTest(file=name):
                self.assertIsNone(spawns.search((ROOT / 'palimpsest' / name).read_text()), f'{name} spawns a process')
        for name in ('domains/repositories/code_index.py', 'domains/repositories/coding.py'):
            text = (ROOT / 'palimpsest' / name).read_text()
            with self.subTest(file=name):
                for match in re.finditer(r'subprocess\.(?:run|Popen|check_output|call)\(\[([^\]]*)', text):
                    self.assertIn("'git'", match.group(1).replace('"', "'"), f'{name}: only git may be spawned')


class RetiredOperationContractTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.td.name) / 'retired.sqlite3', namespace='retire-ns', workspace='retire-ws')
        self.service = Service(self.store)

    def tearDown(self):
        self.td.cleanup()

    def test_every_retired_operation_is_refused_explicitly_not_unknown(self):
        self.assertEqual(set(RETIRED_OPERATIONS), {'langfuse_status', 'openmemory_status', 'session_port', 'graphiti_status',
                                                   'temporal_graph_sync', 'temporal_graph_query', 'temporal_graph_rebuild', 'mem0_extract_candidates'})
        for name, (integration, replacements) in RETIRED_OPERATIONS.items():
            with self.subTest(operation=name):
                self.assertNotIn(name, REGISTRY)
                self.assertNotIn(name, describe()['operations'])
                with self.assertRaises(RetiredOperation) as refused:
                    resolve(name)
                self.assertEqual(refused.exception.code, 'retired_operation')
                self.assertEqual(refused.exception.status, 410)
                self.assertIn('retired in 0.6.0', str(refused.exception))
                self.assertIn(integration, str(refused.exception))
                for replacement in replacements:
                    self.assertIn(replacement, str(refused.exception))
                    self.assertIn(replacement, REGISTRY)
                with self.assertRaises(RetiredOperation):
                    validate(name, {})
                with self.assertRaises(RetiredOperation):
                    self.service.dispatch(name, {'query': 'x', 'content': 'x', 'source': 'x', 'from_harness': 'claude-code', 'to_harness': 'codex'})
        self.assertIn('retired_operations', describe())
        with self.assertRaises(UnknownOperation):
            resolve('definitely_not_an_operation')

    def test_retired_operations_are_not_audited_as_executed(self):
        with self.assertRaises(RetiredOperation):
            self.service.dispatch('temporal_graph_sync', {})
        events = self.store.audit_list(limit=50)
        self.assertFalse([e for e in events if e.get('operation') == 'temporal_graph_sync' and e.get('outcome') == 'ok'])

    def test_mcp_adapter_exposes_native_replacements_not_retired_tools(self):
        if importlib.util.find_spec('mcp') is None:
            self.skipTest('mcp extra not installed')
        import asyncio
        from adapters import palimpsest_mcp
        names = {tool.name for tool in asyncio.run(palimpsest_mcp.mcp.list_tools())}
        for name in RETIRED_OPERATIONS:
            self.assertNotIn(name, names)
        for name in ('trace_status', 'session_export', 'session_import', 'candidate_propose_batch'):
            self.assertIn(name, names)

    def test_retired_environment_selectors_are_refused_not_silently_ignored(self):
        for variable, value in RETIRED_ENV.items():
            with self.subTest(variable=variable), patch.dict(os.environ, {variable: value}):
                with self.assertRaises(RetiredIntegration) as refused:
                    check_environment(os.environ)
                self.assertIn(variable, str(refused.exception))
                with self.assertRaises(RetiredIntegration):
                    Service(self.store)
        # Native/unset values keep working.
        for variable, value in (('PALIMPSEST_MEMORY_BACKEND', 'deterministic'), ('PALIMPSEST_CODE_BACKEND', 'legacy'), ('PALIMPSEST_CODE_BACKEND', 'native')):
            with patch.dict(os.environ, {variable: value}):
                check_environment(os.environ)
                Service(self.store)

    def test_code_index_refuses_codegraph_and_migrates_a_retired_repository_natively(self):
        repo = Path(self.td.name) / 'repo'
        repo.mkdir()
        (repo / 'mod.py').write_text('def alpha():\n    return beta()\n\ndef beta():\n    return 1\n')
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repo), '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-q', '-m', 'init'], check=True)
        with patch.dict(os.environ, {'PALIMPSEST_CODE_BACKEND': 'codegraph'}):
            with self.assertRaises(RetiredIntegration):
                self.service.code_index.index_repository(str(repo))
        # Local git metadata reads are the only process the native index may spawn.
        real_popen = subprocess.Popen
        def git_only(args, *rest, **kwargs):
            command = args[0] if isinstance(args, (list, tuple)) else args
            if command != 'git':
                raise AssertionError(f'no upstream process: {command}')
            return real_popen(args, *rest, **kwargs)
        with patch('subprocess.Popen', side_effect=git_only):
            result = self.service.code_index.index_repository(str(repo))
        self.assertEqual(result['backend'], 'native')
        status = self.service.code_index.status(str(repo))
        self.assertEqual((status['backend'], status['backend_retired']), ('native', False))
        # Simulate a database whose repository was last indexed by CodeGraph.
        with self.service.code_index._conn() as db:
            rid = db.execute('SELECT id FROM code_repositories WHERE path=?', (status['repository']['path'],)).fetchone()[0]
            db.execute('INSERT OR REPLACE INTO code_upstream_backends VALUES(?,?,?,?)', (rid, 'codegraph', '1.6.1', '/tmp/legacy-snapshot'))
            db.execute('INSERT OR REPLACE INTO code_upstream_symbols VALUES(?,?,?)', (rid, 'ext-1', 1))
        self.assertTrue(self.service.code_index.status(str(repo))['backend_retired'])
        with self.assertRaises(RetiredIntegration) as refused:
            self.service.code_index.index_repository(str(repo))
        self.assertIn('PALIMPSEST_CODE_REINDEX_RETIRED', str(refused.exception))
        with patch.dict(os.environ, {'PALIMPSEST_CODE_REINDEX_RETIRED': '1'}), patch('subprocess.Popen', side_effect=git_only):
            migrated = self.service.code_index.index_repository(str(repo))
        self.assertEqual(migrated['migrated_from'], 'codegraph')
        after = self.service.code_index.status(str(repo))
        self.assertEqual((after['backend'], after['backend_version'], after['backend_retired']), ('native', 'native-ast-v1', False))
        self.assertGreater(after['symbol_count'], 0)
        with self.service.code_index._conn() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM code_upstream_symbols WHERE repository_id=?', (rid,)).fetchone()[0], 0)
            snapshot = __import__('json').loads(db.execute('SELECT snapshot FROM code_upstream_backends WHERE repository_id=?', (rid,)).fetchone()[0])
            self.assertEqual(snapshot['version'], 'parser-cache-v1')
            self.assertTrue(snapshot['fingerprints'])
            self.assertEqual(snapshot['previous_backend'], {'backend': 'codegraph', 'version': '1.6.1', 'snapshot': '/tmp/legacy-snapshot'})
        context = self.service.dispatch('code_task_context', {'repository': str(repo), 'task': 'alpha calls beta'})
        self.assertTrue(context['evidence'])

    def test_health_and_research_health_report_native_engine(self):
        health = self.service.dispatch('health', {})
        self.assertTrue(health['native_engine'])
        self.assertEqual(health['external_engines'], [])
        package_version = re.search(r'(?m)^version = "([^"]+)"$',
                                    (ROOT / 'pyproject.toml').read_text()).group(1)
        self.assertEqual(health['version'], package_version)
        # The health version is runtime-derived; a literal cannot drift from the
        # declared package version again.
        source = (ROOT / 'palimpsest/domains/operations/service.py').read_text()
        self.assertIsNone(re.search(r'version="\d+\.\d+\.\d+"', source),
                          'engine health version must be derived, not hardcoded')
        self.assertIn('version=_engine_version(),', source)
        self.assertEqual(len(health['retired_integrations']), 7)
        research = self.service.dispatch('research_health', {})
        self.assertEqual(research['configured_memory_backend'], 'deterministic')
        self.assertEqual(set(research['components']), {'core_store', 'vector'})
        self.assertIn('hms', research['retired_backends'])

    def test_historical_rows_from_retired_integrations_are_preserved_and_still_gated(self):
        # Rows written by the former OpenMemory/Mem0 paths are data, not code:
        # they stay readable and the consent classifier still treats them as unclassified.
        from palimpsest.capture_consent import require_candidate
        cand = self.store.candidate_enqueue('synthetic imported turn', 'openmemory:claude-code:legacy', category='session_turn')
        with self.store._connection() as db:
            row = db.execute('SELECT * FROM semantic_candidates WHERE id=?', (cand['id'],)).fetchone()
            require_candidate(self.store, db, row)
        self.assertEqual(self.store.candidate_inspect(cand['id'])['source'], 'openmemory:claude-code:legacy')
        # The hms-import provenance migration stays registered for historical rows.
        self.assertIn('provenance_migrate_imports', REGISTRY)


if __name__ == '__main__':
    unittest.main()
