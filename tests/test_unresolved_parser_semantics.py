"""Real installed-parser contract; run unchanged under each declared parser pair.

This is a frozen synthetic acceptance corpus, not compiler equivalence or a new
retrieval feature. No database parser-version metadata is edited by this test.
"""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store

CORPUS = {
    'a.js': 'function shared() { return 1; }\n',
    'b.js': 'function shared() { return 2; }\n',
    'client.js': (
        'import { remote } from "external-pkg";\n'
        'function run(obj, key) {\n'
        '  shared();\n'
        '  remote();\n'
        '  obj[key]();\n'
        '  return missing();\n'
        '}\n'
    ),
    'invalid.js': 'function broken( {\n',
    'empty.js': '42;\n',
    'readme.md': '# Notes without a supported source grammar\n',
}
# Independently specified syntax observations, not generated from the extractor.
CLIENT_EDGES = [
    ('external-pkg', 'import', 1), ('remote', 'import', 1),
    ('shared', 'call', 3), ('remote', 'call', 4),
    ('obj[key]', 'call', 5), ('missing', 'call', 6),
]


@unittest.skipUnless(importlib.util.find_spec('tree_sitter_javascript'),
                     'optional code extra not installed')
class UnresolvedParserSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        self.repo.mkdir()
        for name, text in CORPUS.items():
            (self.repo / name).write_text(text)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Test',
                        '-c', 'user.email=t@example.invalid', 'commit', '-qm',
                        'frozen parser corpus'], check=True)
        self.db = Path(self.tmp.name) / 'index.db'
        self.svc = Service(Store(self.db))
        self.svc.dispatch('code_index_repository', {'path': str(self.repo)})

    def overview(self):
        return self.svc.dispatch('code_project_overview',
                                 {'repository': str(self.repo), 'max_bytes': 50000})

    def test_actual_grammar_emits_frozen_symbols_edges_and_syntax_abstention(self):
        from palimpsest.parsers import extract_tree
        symbols, edges = extract_tree(CORPUS['client.js'], 'client.js', 'javascript')
        self.assertEqual([(s['name'], s['kind'], s['line'], s['end_line'])
                          for s in symbols], [('run', 'function', 2, 7)])
        self.assertEqual(sorted((e['target_name'], e['kind'], e['line'])
                                for e in edges), sorted(CLIENT_EDGES))
        for name in ('a.js', 'b.js'):
            symbols, edges = extract_tree(CORPUS[name], name, 'javascript')
            self.assertEqual([(s['name'], s['line']) for s in symbols], [('shared', 1)])
            self.assertEqual(edges, [])
        self.assertEqual(extract_tree(CORPUS['invalid.js'], 'invalid.js', 'javascript'),
                         ([], []))

    def test_real_index_service_and_cli_preserve_exact_diagnostics(self):
        with self.svc.store.read_connection() as db:
            rows = db.execute("""SELECT f.path,e.target_name,e.kind,e.line,e.resolution
                FROM code_edges e JOIN code_files f ON f.id=e.file_id
                ORDER BY f.path,e.target_name,e.line""").fetchall()
        self.assertEqual([tuple(row) for row in rows], sorted([
            ('client.js', target, 'unresolved', line, 'unresolved')
            for target, _, line in CLIENT_EDGES] + [
            ('a.js', 'shared', 'definition', 1, 'unresolved'),
            ('b.js', 'shared', 'definition', 1, 'unresolved'),
            ('client.js', 'run', 'definition', 2, 'resolved')]))
        out = self.overview()
        graph = out['graph']
        self.assertEqual((graph['total'], graph['resolved'], graph['unresolved']),
                         (9, 1, 8))
        diagnostic = graph['unresolved_diagnostics']
        self.assertEqual({g['category']: g['observed_count']
                          for g in diagnostic['categories']},
                         {'ambiguous': 3, 'dynamic_dispatch': 1, 'unclassified': 4})
        samples = [s for g in diagnostic['categories'] for s in g['samples']]
        expected = [('client.js', target, line,
                     'ambiguous' if target == 'shared' else
                     'dynamic_dispatch' if target == 'obj[key]' else 'unclassified')
                    for target, _, line in CLIENT_EDGES]
        expected += [('a.js', 'shared', 1, 'ambiguous'),
                     ('b.js', 'shared', 1, 'ambiguous')]
        self.assertEqual(sorted((s['citation']['file_path'], s['target_name'],
                                 s['citation']['line'], s['category'])
                                for s in samples), sorted(expected))
        for sample in samples:
            citation = sample['citation']
            self.assertEqual(citation['content_hash'], hashlib.sha256(
                CORPUS[citation['file_path']].encode()).hexdigest())
            self.assertEqual(citation['indexed_revision'], out['indexed_revision'])
            self.assertTrue(citation['grounded'])
        self.assertTrue(diagnostic['category_counts_exact'])
        self.assertFalse(diagnostic['truncated'])
        self.assertFalse(diagnostic['full_resolution_claim'])
        cmd = [sys.executable, '-m', 'palimpsest.cli', '--db', str(self.db),
               'code_project_overview', str(self.repo), '--max-bytes', '50000']
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                env=dict(os.environ, PYTHONPATH=str(Path.cwd())))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['graph'], graph)

    def test_same_parser_corpus_withholds_stale_citations_and_foreign_scope(self):
        before = self.overview()['graph']['unresolved_diagnostics']
        self.assertTrue(all(s['citation'] for g in before['categories'] for s in g['samples']))
        (self.repo / 'client.js').write_text(CORPUS['client.js'] + '// changed\n')
        after = self.overview()['graph']['unresolved_diagnostics']
        self.assertEqual(after['diagnosed_count'], 8)
        remaining = [s['citation']['file_path'] for g in after['categories']
                     for s in g['samples'] if s['citation'] is not None]
        self.assertEqual(sorted(remaining), ['a.js', 'b.js'])
        self.assertEqual(sum(s['citation'] is None for g in after['categories']
                             for s in g['samples']), 6)
        foreign = Service(Store(self.db, namespace='foreign', workspace='elsewhere'))
        with self.assertRaisesRegex(ValueError, 'explicitly indexed'):
            foreign.dispatch('code_project_overview', {'repository': str(self.repo)})

    def test_per_file_parse_outcomes_are_visible_through_service_and_cli(self):
        out = self.overview()
        modules = {item['file_path']: item for item in out['modules']}
        self.assertEqual(modules['empty.js']['parse_outcome'], 'no_declarations')
        self.assertEqual(modules['invalid.js']['parse_outcome'], 'syntax_error')
        self.assertEqual(modules['readme.md']['parse_outcome'], 'unsupported_grammar')
        self.assertTrue(modules['invalid.js']['grounded'])
        self.assertEqual(modules['invalid.js']['content_hash'], hashlib.sha256(
            CORPUS['invalid.js'].encode()).hexdigest())
        self.assertFalse(out['graph']['completeness_claimed'])
        self.assertTrue(any('completeness is not claimed' in item
                            for item in out['limitations']))

        unavailable = self.repo / 'unavailable.js'
        unavailable.write_text('function fallbackEvidence() {}\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Test',
                        '-c', 'user.email=t@example.invalid', 'commit', '-qm',
                        'add parser-unavailable fixture'], check=True)
        from unittest.mock import patch
        from palimpsest import parsers
        original = parsers.extract_tree_with_outcome

        def unavailable_parser(text, path, language, *, deadline=None, worker=None):
            if path == 'unavailable.js':
                return [], [], 'parser_unavailable'
            return original(text, path, language, deadline=deadline, worker=worker)

        with patch.object(parsers, 'extract_tree_with_outcome', unavailable_parser):
            self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        out = self.overview()
        modules = {item['file_path']: item for item in out['modules']}
        self.assertEqual(modules['unavailable.js']['parse_outcome'], 'parser_unavailable')
        self.assertTrue(modules['unavailable.js']['grounded'])
        self.assertEqual(modules['unavailable.js']['symbol_count'], 2)
        command = [sys.executable, '-m', 'palimpsest.cli', '--db', str(self.db),
                   'code_project_overview', str(self.repo), '--max-bytes', '50000']
        result = subprocess.run(command, capture_output=True, text=True, timeout=15,
                                env=dict(os.environ, PYTHONPATH=str(Path.cwd())))
        self.assertEqual(result.returncode, 0, result.stderr)
        cli_modules = {item['file_path']: item for item in json.loads(result.stdout)['modules']}
        self.assertEqual(cli_modules['invalid.js']['parse_outcome'], 'syntax_error')
        self.assertEqual(cli_modules['empty.js']['parse_outcome'], 'no_declarations')
        self.assertEqual(cli_modules['unavailable.js']['parse_outcome'], 'parser_unavailable')
