"""Bounded outgoing dependency traversal with no inferred runtime causality."""
import subprocess
import tempfile
import unittest
from pathlib import Path

from contracts.operations import REGISTRY, argument_schema
from palimpsest.service import Service
from palimpsest.store import Store


class OutgoingDependenciesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        (self.repo / 'main.py').write_text('def main():\n    dep()\n')
        (self.repo / 'dep.py').write_text('def dep():\n    leaf()\n')
        (self.repo / 'leaf.py').write_text('def leaf():\n    return 1\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Test', '-c',
                        'user.email=test@example.org', 'commit', '-qm', 'initial'], check=True)
        self.db_path = self.root / 'index.db'
        self.service = Service(Store(self.db_path, namespace='n', workspace='w'))
        self.service.dispatch('code_index_repository', {'path': str(self.repo)})
        with self.service.store._connection() as db:
            repo_id = db.execute('SELECT id FROM code_repositories WHERE path=?', (str(self.repo),)).fetchone()[0]
            self.main_id = db.execute("SELECT id FROM code_symbols WHERE repository_id=? AND qualified_name='main' AND kind='function'", (repo_id,)).fetchone()[0]
            self.dep_id = db.execute("SELECT id FROM code_symbols WHERE repository_id=? AND qualified_name='dep' AND kind='function'", (repo_id,)).fetchone()[0]
            self.leaf_id = db.execute("SELECT id FROM code_symbols WHERE repository_id=? AND qualified_name='leaf' AND kind='function'", (repo_id,)).fetchone()[0]
            main_file = db.execute("SELECT id FROM code_files WHERE repository_id=? AND path='main.py'", (repo_id,)).fetchone()[0]
            dep_file = db.execute("SELECT id FROM code_files WHERE repository_id=? AND path='dep.py'", (repo_id,)).fetchone()[0]
            leaf_file = db.execute("SELECT id FROM code_files WHERE repository_id=? AND path='leaf.py'", (repo_id,)).fetchone()[0]
            db.execute("UPDATE code_edges SET source_symbol_id=?,resolved_symbol_id=?,kind='call',resolution='resolved' WHERE repository_id=? AND target_name='dep' AND file_id=?",
                       (self.main_id, self.dep_id, repo_id, main_file))
            db.execute("UPDATE code_edges SET source_symbol_id=?,resolved_symbol_id=?,kind='call',resolution='resolved' WHERE repository_id=? AND target_name='leaf' AND file_id=?",
                       (self.dep_id, self.leaf_id, repo_id, dep_file))
            db.execute("INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,resolution,precision) VALUES(?,?,?,?,?,?,?,?,?)",
                       (repo_id, self.leaf_id, 'main', 'call', leaf_file, 1, self.main_id, 'resolved', 1.0))
            db.execute("INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line,resolution,precision) VALUES(?,?,?,?,?,?,?,?)",
                       (repo_id, self.main_id, 'vendor.api.run', 'unresolved', main_file, 2, 'unresolved', 0.0))

    def call(self, **args):
        return self.service.dispatch('code_outgoing_dependencies', {
            'repository': str(self.repo), 'symbol_id': self.main_id, 'kinds': ['call'], **args
        })

    def test_resolved_walk_and_unresolved_external_import_are_distinct(self):
        result = self.call(depth=3)
        self.assertEqual(result['version'], 'code-outgoing-dependencies-v1')
        self.assertEqual([edge['target_symbol_id'] for edge in result['results']], [self.dep_id, self.leaf_id, self.main_id])
        self.assertTrue(all(edge['resolution'] == 'resolved' for edge in result['results']))
        self.assertTrue(all(edge['citation']['content_hash'] for edge in result['results']))
        self.assertEqual(result['unresolved_refs'][0]['target_name'], 'vendor.api.run')
        self.assertEqual(result['unresolved_refs'][0]['resolution'], 'unresolved')
        self.assertNotIn('vendor.api.run', [edge['target'] for edge in result['results']])
        self.assertNotIn('snippet', result['results'][0]['citation'])
        bounded = self.call(depth=3, max_bytes=2000)
        self.assertLessEqual(len(__import__('json').dumps(bounded).encode()), 2000)
        self.assertTrue(bounded['truncated'])

    def test_byte_budget_refuses_a_page_that_cannot_advance(self):
        with self.service.store.transaction() as db:
            db.execute('UPDATE code_symbols SET qualified_name=? WHERE id=?',
                       ('long_target_' + 'x' * 2500, self.dep_id))
        with self.assertRaisesRegex(ValueError, 'one dependency edge exceeds max_bytes'):
            self.call(depth=1, limit=1, max_bytes=2000)
        result = self.call(depth=1, limit=1, max_bytes=8000)
        self.assertEqual(len(result['results']), 1)
        self.assertEqual(result['results'][0]['target_symbol_id'], self.dep_id)

    def test_kind_filter_and_snapshot_pagination(self):
        filtered = self.call(kinds=['import'], depth=1)
        self.assertEqual(filtered['results'], [])
        self.assertEqual(filtered['kinds'], ['import'])
        self.assertTrue(all(row['resolution'] == 'unresolved' for row in filtered['unresolved_refs']))
        first = self.call(depth=3, limit=1)
        self.assertIsNotNone(first['next_offset'])
        second = self.call(depth=3, limit=1, offset=first['next_offset'], snapshot=first['snapshot_id'])
        self.assertNotEqual(first['results'][0]['target_symbol_id'], second['results'][0]['target_symbol_id'])

    def test_fan_out_cap_returns_partial_flag(self):
        with self.service.store.transaction() as db:
            repo_id = db.execute('SELECT id FROM code_repositories WHERE path=?', (str(self.repo),)).fetchone()[0]
            main_file = db.execute("SELECT id FROM code_files WHERE repository_id=? AND path='main.py'", (repo_id,)).fetchone()[0]
            db.executemany(
                "INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,resolution,precision) VALUES(?,?,?,?,?,?,?,?,?)",
                ((repo_id, self.main_id, 'dep', 'call', main_file, 2, self.dep_id, 'resolved', 1.0)
                 for _ in range(60)),
            )
        result = self.call(depth=1)
        self.assertTrue(result['partial'])
        self.assertIn('fan_out_limit', result['partial_reasons'])
        self.assertTrue(result['truncated'])

    def test_foreign_workspace_cannot_read_private_repository(self):
        other = Service(Store(self.db_path, namespace='n', workspace='other'))
        with self.assertRaisesRegex(ValueError, 'explicitly indexed'):
            other.dispatch('code_outgoing_dependencies', {
                'repository': str(self.repo), 'symbol_id': self.main_id, 'kinds': ['call']})

    def test_global_unresolved_sample_reports_omitted_observations(self):
        with self.service.store.transaction() as db:
            repo_id = db.execute('SELECT id FROM code_repositories WHERE path=?', (str(self.repo),)).fetchone()[0]
            file_id = db.execute("SELECT id FROM code_files WHERE repository_id=? AND path='dep.py'", (repo_id,)).fetchone()[0]
            db.executemany(
                "INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line,resolution,precision) VALUES(?,?,?,?,?,?,?,?)",
                ((repo_id, self.dep_id, 'vendor.external_' + str(i), 'unresolved', file_id, 2, 'unresolved', 0.0)
                 for i in range(50)))
        result = self.call(depth=2, max_bytes=30000)
        self.assertEqual(len(result['unresolved_refs']), 50)
        self.assertTrue(result['partial'])
        self.assertIn('unresolved_limit', result['partial_reasons'])
        self.assertTrue(result['truncated'])

    def test_stale_target_is_withheld_and_stale_selected_source_refused(self):
        self.assertTrue(self.call(depth=2)['results'])
        (self.repo / 'dep.py').write_text('def dep():\n    return 9\n')
        result = self.call(depth=2)
        self.assertEqual(result['results'], [])
        self.assertGreater(result['stale_withheld'], 0)
        (self.repo / 'main.py').write_text('def main():\n    return 8\n')
        with self.assertRaisesRegex(ValueError, 'source is stale'):
            self.call()

    def test_refresh_invalidates_continuation_snapshot(self):
        first = self.call(depth=3, limit=1)
        self.assertEqual(first['next_offset'], 1)
        self.service.dispatch('code_refresh', {'repository': str(self.repo)})
        with self.assertRaisesRegex(ValueError, 'snapshot changed'):
            self.call(depth=3, limit=1, offset=1, snapshot=first['snapshot_id'])

    def test_foreign_repository_cannot_select_existing_symbol(self):
        other = self.root / 'other'
        other.mkdir()
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        (other / 'other.py').write_text('def other():\n    return 1\n')
        subprocess.run(['git', '-C', str(other), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(other), '-c', 'user.name=Test', '-c',
                        'user.email=test@example.org', 'commit', '-qm', 'other'], check=True)
        self.service.dispatch('code_index_repository', {'path': str(other)})
        with self.assertRaisesRegex(ValueError, 'selected repository'):
            self.service.dispatch('code_outgoing_dependencies', {
                'repository': str(other), 'symbol_id': self.main_id, 'kinds': ['call']})

    def test_real_indexed_external_import_remains_an_unresolved_observation(self):
        (self.repo / 'main.py').write_text('import vendor_missing\n\ndef main():\n    dep()\n')
        self.service.dispatch('code_refresh', {'repository': str(self.repo)})
        with self.service.store._connection() as db:
            symbol_id = db.execute("SELECT s.id FROM code_symbols s JOIN code_files f ON f.id=s.file_id WHERE f.path='main.py' AND s.kind='module'").fetchone()[0]
        result = self.service.dispatch('code_outgoing_dependencies', {
            'repository': str(self.repo), 'symbol_id': symbol_id, 'kinds': ['import']})
        self.assertEqual(result['results'], [])
        refs = [row for row in result['unresolved_refs'] if row['target_name'] == 'vendor_missing']
        self.assertTrue(refs)
        self.assertEqual(refs[0]['resolution'], 'unresolved')
        self.assertEqual(refs[0]['citation']['file_path'], 'main.py')
        self.assertEqual(refs[0]['citation']['line'], 1)
        self.assertTrue(refs[0]['citation']['content_hash'])

    def test_operation_and_mcp_contracts_are_explicit(self):
        expected = {'repository', 'symbol_id', 'snapshot', 'kinds', 'depth', 'limit', 'offset', 'max_bytes'}
        self.assertEqual(REGISTRY['code_outgoing_dependencies'].args, frozenset(expected))
        self.assertEqual(REGISTRY['code_outgoing_dependencies'].required,
                         frozenset({'repository', 'symbol_id', 'kinds'}))
        self.assertEqual(argument_schema('code_outgoing_dependencies', 'kinds')['maxItems'], 3)
        with self.assertRaises(ValueError):
            self.call(kinds=['runtime'])
        with self.assertRaises(ValueError):
            self.call(depth=True)


if __name__ == '__main__':
    unittest.main()
