"""Scoped project inventory with bounded fresh citations, not architecture inference."""
import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests import test_coding_tools


class ProjectOverviewTests(unittest.TestCase):
    setUp = test_coding_tools.CodingToolsTests.setUp

    def overview(self, **kwargs):
        return self.svc.dispatch('code_project_overview', dict(repository=str(self.repo), **kwargs))

    def test_service_returns_indexed_counts_and_hash_checked_citations(self):
        out = self.overview()
        self.assertEqual(out['version'], 'project-overview-v2')
        self.assertEqual(out['indexed_counts']['files'], 2)
        self.assertGreater(out['indexed_counts']['symbols'], 0)
        self.assertGreater(out['indexed_counts']['modules'], 0)
        self.assertGreater(out['graph']['resolved'], 0)
        self.assertGreater(out['graph']['unresolved'], 0)
        self.assertEqual(out['graph']['total'], out['graph']['resolved'] + out['graph']['unresolved'])
        self.assertEqual(out['languages'], [{'language': 'python', 'files': 2}])
        self.assertEqual([m['file_path'] for m in out['modules']], ['app.py', 'test_app.py'])
        for item in out['modules']:
            self.assertEqual(item['content_hash'], hashlib.sha256((self.repo / item['file_path']).read_bytes()).hexdigest())
            self.assertEqual(item['indexed_revision'], out['indexed_revision'])
            self.assertEqual(item['line_start'], 1)
            self.assertTrue(item['grounded'])
        self.assertFalse(out['freshness']['exhaustive'])
        self.assertFalse(out['freshness']['revision_stale'])
        self.assertFalse(out['truncated'])
        self.assertTrue(out['aggregate_status_all_complete'])
        self.assertTrue(all(status['status'] == 'complete'
                            for status in out['aggregate_status'].values()))
        self.assertLessEqual(len(json.dumps(out).encode('utf-8')), 6000)

    def test_graph_resolution_coverage_is_partitioned_by_language_and_edge_kind(self):
        (self.repo / 'helper.js').write_text('function jsCaller() { return greet(); }\n')
        (self.repo / 'settings.json').write_text('{"task": "app.greet"}\n')
        (self.repo / 'opaque.data').write_text('unclassified tracked document\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        with self.svc.store.transaction() as db:
            repo_id = db.execute('SELECT id FROM code_repositories WHERE path=?',
                                 (str(self.repo.resolve()),)).fetchone()[0]
            file_id = db.execute('SELECT id FROM code_files WHERE repository_id=? AND path=?',
                                 (repo_id, 'opaque.data')).fetchone()[0]
            db.execute('''INSERT INTO code_edges(repository_id,target_name,kind,file_id,line)
                VALUES(?, 'legacy_target', '', ?, 1)''', (repo_id, file_id))

        out = self.overview()
        coverage = out['graph']['coverage_by_language_edge_kind']
        self.assertTrue(any(row['language'] == 'javascript' for row in coverage))
        self.assertTrue(any(row['language'] == 'unclassified' and row['edge_kind'] == 'configuration'
                            for row in coverage))
        self.assertTrue(any(row['language'] == 'unclassified' and row['edge_kind'] == 'unknown'
                            for row in coverage))
        self.assertEqual(sum(row['total'] for row in coverage), out['graph']['total'])
        self.assertTrue(all(row['total'] == row['resolved'] + row['unresolved'] for row in coverage))
        self.assertEqual(coverage, sorted(coverage, key=lambda row: (row['language'], row['edge_kind'])))
        self.assertFalse(out['graph']['coverage_truncated'])
        self.assertEqual(coverage, self.overview()['graph']['coverage_by_language_edge_kind'])

    def test_module_cycle_summary_reports_mutual_imports_not_execution(self):
        (self.repo / 'cycle_a.py').write_text('import cycle_b\n')
        (self.repo / 'cycle_b.py').write_text('import cycle_a\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})

        summary = self.overview(max_bytes=50000)['graph']['module_cycles']
        self.assertEqual(summary['status'], 'complete')
        self.assertEqual(summary['basis'], 'resolved_static_module_import_edges')
        self.assertEqual(summary['observed_cycle_count'], 1)
        self.assertEqual(
            [member['file_path'] for member in summary['cycles'][0]['members']],
            ['cycle_a.py', 'cycle_b.py'],
        )
        self.assertFalse(summary['claims_execution_cycles'])
        self.assertFalse(summary['full_graph_claimed'])
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        self.assertEqual(self.overview(max_bytes=50000)['graph']['module_cycles'], summary)

    def test_module_cycle_summary_excludes_unresolved_imports_and_marks_incomplete(self):
        (self.repo / 'cycle_a.py').write_text('import cycle_b\n')
        (self.repo / 'cycle_b.py').write_text('import not_indexed\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})

        summary = self.overview(max_bytes=50000)['graph']['module_cycles']
        self.assertEqual(summary['status'], 'incomplete')
        self.assertEqual(summary['reason'], 'unresolved_module_imports')
        self.assertEqual(summary['cycles'], [])
        self.assertFalse(summary['cycle_count_exact'])
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        self.assertEqual(
            self.overview(max_bytes=50000)['graph']['module_cycles']['reason'],
            'unresolved_module_imports',
        )

    def test_missing_file_edges_remain_in_unknown_language_group(self):
        with self.svc.store.transaction() as db:
            rid = self.svc.code_index._rid(str(self.repo))
            db.execute("INSERT INTO code_edges(repository_id,target_name,kind,file_id,line) VALUES(?,?,?,?,1)",
                       (rid, 'missing_file_observation', 'reference', -123))
        out = self.overview(max_bytes=50000)
        coverage = out['graph']['coverage_by_language_edge_kind']
        self.assertEqual(sum(row['total'] for row in coverage), out['graph']['total'])
        unknown = [row for row in coverage if row['language'] == 'unclassified']
        self.assertEqual(unknown, [{'language': 'unclassified', 'edge_kind': 'reference',
                                   'total': 1, 'resolved': 0, 'unresolved': 1}])
        self.assertFalse(out['graph']['coverage_truncated'])

    def test_foreign_file_language_cannot_label_scoped_edge(self):
        with self.svc.store.transaction() as db:
            rid = self.svc.code_index._rid(str(self.repo))
            file_id = db.execute('SELECT id FROM code_files WHERE repository_id=? LIMIT 1', (rid,)).fetchone()[0]
            db.execute('UPDATE code_files SET repository_id=?,language=? WHERE id=?',
                       (rid + 1000, 'foreign-sensitive-language', file_id))
        out = self.overview(max_bytes=50000)
        coverage = out['graph']['coverage_by_language_edge_kind']
        self.assertEqual(sum(row['total'] for row in coverage), out['graph']['total'])
        self.assertNotIn('foreign-sensitive-language', json.dumps(out))
        self.assertTrue(any(row['language'] == 'unclassified' for row in coverage))

    def test_graph_coverage_row_budget_is_explicit(self):
        with self.svc.store.transaction() as db:
            repo_id = db.execute('SELECT id FROM code_repositories WHERE path=?',
                                 (str(self.repo.resolve()),)).fetchone()[0]
            file_id = db.execute('SELECT id FROM code_files WHERE repository_id=? ORDER BY path LIMIT 1',
                                 (repo_id,)).fetchone()[0]
            for number in range(80):
                db.execute('''INSERT INTO code_edges(repository_id,target_name,kind,file_id,line)
                    VALUES(?,?,?,?,1)''',
                    (repo_id, f'synthetic_target_{number}', f'synthetic_kind_{number}', file_id))

        out = self.overview(max_bytes=50000)
        graph = out['graph']
        self.assertEqual(len(graph['coverage_by_language_edge_kind']), graph['coverage_row_limit'])
        self.assertTrue(graph['coverage_truncated'])
        self.assertTrue(out['truncated'])
        self.assertLessEqual(len(graph['coverage_by_language_edge_kind']), 64)
        small = self.overview(max_bytes=1500)
        self.assertLessEqual(len(json.dumps(small).encode('utf-8')), 1500)
        self.assertTrue(small['graph']['coverage_truncated'])

    def test_unresolved_diagnostics_classify_only_indexed_ambiguity(self):
        (self.repo / 'other.py').write_text('def greet(name): return name\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        out = self.overview()
        self.assertIn('unresolved_diagnostics', out['graph'])
        diagnostic = out['graph']['unresolved_diagnostics']
        ambiguous = next(row for row in diagnostic['categories'] if row['category'] == 'ambiguous')
        self.assertGreater(ambiguous['observed_count'], 0)
        cited = next(sample for sample in ambiguous['samples'] if sample['citation'])
        self.assertEqual(cited['citation']['indexed_revision'], out['indexed_revision'])
        self.assertEqual(cited['citation']['content_hash'], hashlib.sha256(
            (self.repo / cited['citation']['file_path']).read_bytes()).hexdigest())
        self.assertFalse(diagnostic['full_resolution_claim'])
        self.assertTrue(diagnostic['category_counts_exact'])
        self.assertLessEqual(diagnostic['diagnosed_count'], diagnostic['row_limit'])
        stale_path = self.repo / cited['citation']['file_path']
        stale_path.write_text(stale_path.read_text() + '\n# changed after indexing\n')
        after_change = self.overview()['graph']['unresolved_diagnostics']
        stale_sample = next(sample for row in after_change['categories']
                            for sample in row['samples']
                            if sample['target_name'] == cited['target_name']
                            and sample['citation'] is None)
        self.assertIsNone(stale_sample['citation'])

    def test_unresolved_diagnostics_abstain_on_external_and_dynamic_hypotheses(self):
        (self.repo / 'uncertain.py').write_text(
            'import requests\ndef invoke(obj, name):\n    return getattr(obj, name)()\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        first = self.overview()['graph']['unresolved_diagnostics']
        second = self.overview()['graph']['unresolved_diagnostics']
        self.assertEqual(first, second)
        with self.svc.store.transaction() as db:
            db.execute("UPDATE code_upstream_backends SET version='alternate-parser-test' WHERE repository_id=(SELECT id FROM code_repositories WHERE path=?)",
                       (str(self.repo.resolve()),))
        self.assertEqual(first, self.overview()['graph']['unresolved_diagnostics'])
        self.assertFalse(first['full_resolution_claim'])
        self.assertIn('other causes are unclassified', first['classification_scope'])
        self.assertTrue(all(row['category'] in {'ambiguous', 'unclassified'}
                            for row in first['categories']))

    def test_unresolved_diagnostic_rows_have_a_hard_cap_and_partial_flag(self):
        with self.svc.store.transaction() as db:
            rid = db.execute('SELECT id FROM code_repositories WHERE path=?',
                             (str(self.repo.resolve()),)).fetchone()[0]
            fid = db.execute('SELECT id FROM code_files WHERE repository_id=? ORDER BY path LIMIT 1',
                             (rid,)).fetchone()[0]
            for number in range(40):
                db.execute('''INSERT INTO code_edges(repository_id,target_name,kind,file_id,line,resolution)
                    VALUES(?,?,?,?,?,'unresolved')''',
                    (rid, f'unknown_target_{number}', 'unresolved', fid, number + 1))
        diagnostic = self.overview()['graph']['unresolved_diagnostics']
        self.assertEqual(diagnostic['row_limit'], 32)
        self.assertEqual(diagnostic['diagnosed_count'], 32)
        self.assertTrue(diagnostic['truncated'])
        self.assertFalse(diagnostic['category_counts_exact'])

    def test_unresolved_diagnostics_include_missing_source_metadata(self):
        with self.svc.store.transaction() as db:
            rid = self.svc.code_index._rid(str(self.repo))
            db.execute("INSERT INTO code_edges(repository_id,target_name,kind,file_id,line) VALUES(?,?,?,?,1)",
                       (rid, 'missing_source', 'reference', -123))
        out = self.overview(max_bytes=50000)
        diagnostic = out['graph']['unresolved_diagnostics']
        self.assertEqual(diagnostic['diagnosed_count'], out['graph']['unresolved'])
        self.assertTrue(diagnostic['category_counts_exact'])
        sample = next(s for g in diagnostic['categories'] for s in g['samples']
                      if s['target_name'] == 'missing_source')
        self.assertEqual(sample['category'], 'unclassified')
        self.assertIsNone(sample['citation'])

    def test_unresolved_diagnostics_withhold_foreign_file_citation(self):
        with self.svc.store.transaction() as db:
            rid = self.svc.code_index._rid(str(self.repo))
            foreign_id = db.execute("SELECT id FROM code_files WHERE repository_id=? AND path='app.py'", (rid,)).fetchone()[0]
            local_hash = db.execute("SELECT hash FROM code_files WHERE repository_id=? AND path='test_app.py'", (rid,)).fetchone()[0]
            db.execute("UPDATE code_files SET repository_id=?,path='test_app.py',hash=?,revision='foreign-sensitive-revision' WHERE id=?",
                       (rid + 1000, local_hash, foreign_id))
            db.execute("INSERT INTO code_edges(repository_id,target_name,kind,file_id,line) VALUES(?,?,?,?,1)",
                       (rid, 'foreign_source', 'reference', foreign_id))
        out = self.overview(max_bytes=50000)
        diagnostic = out['graph']['unresolved_diagnostics']
        sample = next(s for g in diagnostic['categories'] for s in g['samples']
                      if s['target_name'] == 'foreign_source')
        self.assertIsNone(sample['citation'])
        self.assertNotIn('foreign-sensitive-revision', json.dumps(out))
        self.assertEqual(diagnostic['diagnosed_count'], out['graph']['unresolved'])

    def test_stale_sample_is_withheld_and_reported_as_partial(self):
        baseline = self.overview()
        self.assertIn('app.py', [x['file_path'] for x in baseline['modules']])
        path = self.repo / 'app.py'
        stat = path.stat()
        old = path.read_bytes()
        new = old.replace(b'greet', b'other')
        self.assertEqual(len(old), len(new))
        path.write_bytes(new)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        out = self.overview()
        self.assertNotIn('app.py', [x['file_path'] for x in out['modules']])
        self.assertEqual(out['freshness']['stale_sampled_files'], 1)
        self.assertEqual(out['indexed_counts'], baseline['indexed_counts'])
        self.assertTrue(out['truncated'])

    def test_scope_is_bound_and_latest_other_repository_cannot_substitute(self):
        foreign = Service(Store(Path(self.tmp.name) / 'index.db', namespace='foreign', workspace='elsewhere'))
        with self.assertRaises(ValueError):
            foreign.dispatch('code_project_overview', {'repository': str(self.repo)})
        with self.assertRaises(ValueError):
            self.overview(namespace='foreign')
        with self.assertRaises(ValueError):
            self.svc.dispatch('code_project_overview', {'repository': str(self.repo / 'missing')})
        other = Path(self.tmp.name) / 'other'
        other.mkdir()
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        (other / 'other.py').write_text('def unrelated(): return 1\n')
        subprocess.run(['git', '-C', str(other), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(other), '-c', 'user.name=Test', '-c', 'user.email=t@example.invalid', 'commit', '-qm', 'other'], check=True)
        self.svc.dispatch('code_index_repository', {'path': str(other)})
        self.assertEqual([x['file_path'] for x in self.overview()['modules']], ['app.py', 'test_app.py'])

    def test_budget_and_read_count_are_bounded_without_promoting_memory(self):
        from unittest.mock import patch
        read = self.svc.code_index._read_source
        with self.svc.store.read_connection() as db:
            before = db.execute('SELECT count(*) FROM memories').fetchone()[0]
        with patch.object(self.svc.code_index, '_read_source', wraps=read) as observed:
            out = self.overview(limit=1, max_bytes=1500)
        self.assertEqual(observed.call_count, 1)
        self.assertTrue(out['truncated'])
        self.assertLessEqual(len(json.dumps(out).encode('utf-8')), 1500)
        with self.svc.store.read_connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], before)
        for field, values in [('limit', (0, 31, True, 1.0, '1', None)), ('max_bytes', (1499, 50001, False, 1500.0, None))]:
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.overview(**{field: value})

    def test_head_drift_is_reported_without_implicit_reindex(self):
        before = self.overview()
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Test', '-c', 'user.email=t@example.invalid', 'commit', '--allow-empty', '-qm', 'head drift'], check=True)
        out = self.overview()
        self.assertTrue(out['freshness']['revision_stale'])
        self.assertEqual(out['indexed_revision'], before['indexed_revision'])
        self.assertEqual(out['indexed_counts'], before['indexed_counts'])
        self.assertNotEqual(out['freshness']['head_revision'], out['indexed_revision'])

    def test_real_cli_returns_parsed_citations_and_rejects_invalid_budget(self):
        command = [sys.executable, '-m', 'palimpsest.cli', '--db', str(Path(self.tmp.name) / 'index.db'), 'code_project_overview', str(self.repo)]
        result = subprocess.run([*command, '--max-bytes', '1500'], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertTrue(out['modules'])
        self.assertEqual(out['indexed_counts']['files'], 2)
        self.assertLessEqual(len(json.dumps(out).encode('utf-8')), 1500)
        invalid = subprocess.run([*command, '--max-bytes', '1'], capture_output=True, text=True, timeout=15)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn('max_bytes must', invalid.stderr)
        wide = subprocess.run([*command, '--max-bytes', '50000'], capture_output=True, text=True, timeout=15)
        self.assertEqual(wide.returncode, 0, wide.stderr)
        coverage = json.loads(wide.stdout)['graph']
        self.assertTrue(coverage['coverage_by_language_edge_kind'])
        self.assertEqual(sum(row['total'] for row in coverage['coverage_by_language_edge_kind']), coverage['total'])
        self.assertFalse(coverage['coverage_truncated'])
        self.assertGreater(coverage['unresolved_diagnostics']['diagnosed_count'], 0)
        self.assertTrue(any(s['citation'] for g in coverage['unresolved_diagnostics']['categories'] for s in g['samples']))

    def test_oversized_parser_outcome_manifest_is_not_materialized(self):
        from unittest.mock import patch
        from palimpsest.project_overview import MAX_PARSE_OUTCOME_METADATA_BYTES
        with self.svc.store.transaction() as db:
            rid = self.svc.code_index._rid(str(self.repo))
            db.execute('UPDATE code_upstream_backends SET snapshot=? WHERE repository_id=?',
                       ('x' * (MAX_PARSE_OUTCOME_METADATA_BYTES + 1), rid))
        original_read = self.svc.code_index._read_source
        with (
            patch.object(self.svc.code_index, '_read_source', wraps=original_read) as read_source,
            patch.object(self.svc.code_index, '_snapshot_policy_sql',
                         side_effect=AssertionError('unbounded snapshot SQL was used')) as policy_sql,
        ):
            out = self.overview(max_bytes=50000)
        self.assertEqual(read_source.call_count, 0)
        self.assertEqual(policy_sql.call_count, 0)
        self.assertEqual(out['parse_outcome_metadata']['status'], 'size_limited')
        self.assertEqual(
            out['aggregate_status']['exclusion_policy'],
            {'status': 'incomplete', 'exact': False,
             'reason': 'policy_receipt_size_limited'},
        )
        self.assertEqual(out['modules'], [])
        self.assertEqual(out['graph']['unresolved_diagnostics']['status'], 'incomplete')
        self.assertEqual(out['graph']['unresolved_diagnostics']['categories'], [])
        self.assertIsNone(out['graph']['unresolved_diagnostics']['diagnosed_count'])
        self.assertFalse(out['graph']['completeness_claimed'])
        rendered = json.dumps(out)
        self.assertNotIn('app.py', rendered)
        self.assertNotIn('greet', rendered)

    def test_missing_or_corrupt_policy_receipts_are_status_only(self):
        from unittest.mock import patch

        rid = self.svc.code_index._rid(str(self.repo))
        original_read = self.svc.code_index._read_source
        for snapshot in (None, '{"version":"parser-cache-v1","exclusion_policy":{}}'):
            with self.subTest(snapshot=snapshot), self.svc.store.transaction() as db:
                if snapshot is None:
                    db.execute('DELETE FROM code_upstream_backends WHERE repository_id=?', (rid,))
                else:
                    db.execute('''INSERT INTO code_upstream_backends(repository_id,backend,version,snapshot)
                        VALUES(?,?,?,?) ON CONFLICT(repository_id) DO UPDATE SET snapshot=excluded.snapshot''',
                               (rid, 'native', 'native-ast-v1', snapshot))
            with patch.object(self.svc.code_index, '_read_source', wraps=original_read) as read_source:
                out = self.overview(max_bytes=50000)
            self.assertEqual(read_source.call_count, 0)
            self.assertEqual(out['modules'], [])
            self.assertFalse(out['graph']['completeness_claimed'])
            self.assertEqual(out['aggregate_status']['exclusion_policy']['status'], 'incomplete')
            self.assertEqual(out['graph']['unresolved_diagnostics']['categories'], [])

    def test_incomplete_policy_coverage_is_reported_while_valid_evidence_remains(self):
        from unittest.mock import patch

        # Produce genuine partial coverage through the public lifecycle rather
        # than editing totals without their versioned admission diagnostics.
        (self.repo / 'unavailable.dat').write_bytes(b'\0unsafe-text')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        refreshed = self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        self.assertEqual(refreshed['coverage']['unavailable_path_count'], 1)
        self.assertEqual(refreshed['coverage']['unavailable_path_counts'], {'unsafe_text': 1})
        self.assertEqual(refreshed['coverage']['indexed_path_count'], 2)

        original_read = self.svc.code_index._read_source
        with patch.object(self.svc.code_index, '_read_source', wraps=original_read) as read_source:
            out = self.overview(max_bytes=50000)
        self.assertGreater(read_source.call_count, 0)
        self.assertEqual(out['aggregate_status']['exclusion_policy'],
                         {'status': 'incomplete', 'exact': False,
                          'reason': 'policy_coverage_incomplete'})
        self.assertEqual([item['file_path'] for item in out['modules']], ['app.py', 'test_app.py'])
        self.assertGreater(out['graph']['unresolved_diagnostics']['diagnosed_count'], 0)
        self.assertTrue(out['aggregate_status_all_complete'] is False)

    def test_inconsistent_admission_counts_withhold_overview_source_evidence(self):
        from unittest.mock import patch

        baseline = self.overview(max_bytes=50000)
        self.assertEqual([item['file_path'] for item in baseline['modules']],
                         ['app.py', 'test_app.py'])
        rid = self.svc.code_index._rid(str(self.repo))
        with self.svc.store.transaction() as db:
            raw = db.execute(
                'SELECT snapshot FROM code_upstream_backends WHERE repository_id=?',
                (rid,),
            ).fetchone()[0]
        original = json.loads(raw)
        original_read = self.svc.code_index._read_source
        for counts in ({'unsafe_text': 1}, {'PRIVATE_LABEL_CANARY': 1}):
            with self.subTest(counts=counts):
                manifest = json.loads(json.dumps(original))
                manifest['exclusion_policy']['unavailable_path_counts'] = counts
                with self.svc.store.transaction() as db:
                    db.execute(
                        'UPDATE code_upstream_backends SET snapshot=? WHERE repository_id=?',
                        (json.dumps(manifest), rid),
                    )
                with patch.object(self.svc.code_index, '_read_source',
                                  wraps=original_read) as read_source:
                    out = self.overview(max_bytes=50000)
                self.assertEqual(read_source.call_count, 0)
                self.assertEqual(out['modules'], [])
                self.assertFalse(out['graph']['completeness_claimed'])
                self.assertEqual(out['aggregate_status']['exclusion_policy']['status'],
                                 'incomplete')
                rendered = json.dumps(out)
                for private in ('app.py', 'test_app.py', 'PRIVATE_LABEL_CANARY'):
                    self.assertNotIn(private, rendered)

    def test_currently_excluded_indexed_path_is_not_read_or_cited(self):
        from unittest.mock import patch
        from palimpsest.code_index import _EXCLUDED_PARTS

        original_read = self.svc.code_index._read_source
        original_policy = self.svc.code_index._exclusion_policy_status_from_sql
        with (
            patch('palimpsest.code_index._EXCLUDED_PARTS', _EXCLUDED_PARTS | {'app.py'}),
            patch.object(self.svc.code_index, '_exclusion_policy_status_from_sql',
                         wraps=original_policy) as policy_status,
            patch.object(self.svc.code_index, '_read_source', wraps=original_read) as read_source,
        ):
            # Hold the indexed receipt as current to exercise the per-path
            # defense independently of the repository-wide drift refusal.
            policy_status.return_value = {
                **self.svc.code_index._exclusion_policy_receipt(),
                'refresh_required': False,
                'refresh_reason': None,
                'indexed_coverage': {
                    'partial': False,
                    'fingerprint': self.svc.code_index._exclusion_policy_receipt()['fingerprint'],
                },
            }
            out = self.overview(max_bytes=50000)
        self.assertFalse(any(call.args[1] == 'app.py' for call in read_source.call_args_list))
        self.assertNotIn('app.py', [item['file_path'] for item in out['modules']])
        self.assertNotIn('app.py', json.dumps(out['graph']['unresolved_diagnostics']))
        self.assertTrue(out['modules'])

    def test_newly_excluded_file_is_not_read_by_overview_after_policy_drift(self):
        from unittest.mock import patch
        from palimpsest.code_index import ExclusionPolicyRefreshRequired, _EXCLUDED_PARTS

        original_read = self.svc.code_index._read_source
        with (
            patch('palimpsest.code_index._EXCLUDED_PARTS', _EXCLUDED_PARTS | {'app.py'}),
            patch.object(self.svc.code_index, '_read_source', wraps=original_read) as read_source,
        ):
            with self.assertRaises(ExclusionPolicyRefreshRequired) as raised:
                self.overview(max_bytes=50000)
        self.assertEqual(read_source.call_count, 0)
        self.assertNotIn('app.py', str(raised.exception))

    def test_serialized_budget_charges_escaped_unicode_paths(self):
        name = '项目"' * 12 + '.py'
        (self.repo / name).write_text('def extra(): return 2\n')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.'], check=True)
        self.svc.dispatch('code_refresh', {'repository': str(self.repo)})
        wide = self.overview(max_bytes=6000)
        self.assertIn(name, [x['file_path'] for x in wide['modules']])
        small = self.overview(max_bytes=1500)
        self.assertLessEqual(len(json.dumps(small).encode('utf-8')), 1500)
        self.assertTrue(small['truncated'])

    def test_large_graph_returns_null_incomplete_aggregate_then_recovers(self):
        from unittest.mock import patch
        with self.svc.store.transaction() as db:
            rid = self.svc.code_index._rid(str(self.repo))
            file_id = db.execute('SELECT id FROM code_files WHERE repository_id=? LIMIT 1', (rid,)).fetchone()[0]
            db.executemany(
                'INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line) VALUES(?,NULL,?,?,?,1)',
                ((rid, f'target_{n}', 'reference', file_id) for n in range(40000)),
            )
        with patch('palimpsest.project_overview.MAX_SQL_STEPS', 20000), \
             patch('palimpsest.project_overview.OVERVIEW_TIMEOUT_SECONDS', 5):
            out = self.overview()
        self.assertEqual(out['aggregate_status']['graph']['status'], 'incomplete')
        self.assertEqual(out['aggregate_status']['graph']['reason'], 'sql_step_limit')
        self.assertIsNone(out['graph']['total'])
        self.assertIsNone(out['graph']['resolved'])
        self.assertIsNone(out['graph']['unresolved'])
        self.assertEqual(out['aggregate_status']['graph_coverage']['status'], 'incomplete')
        self.assertIsNone(out['graph']['coverage_by_language_edge_kind'])
        self.assertEqual(out['graph']['unresolved_diagnostics']['status'], 'incomplete')
        self.assertIsNone(out['graph']['unresolved_diagnostics']['diagnosed_count'])
        self.assertFalse(out['graph']['unresolved_diagnostics']['category_counts_exact'])
        self.assertTrue(out['truncated'])
        self.assertFalse(out['aggregate_status_all_complete'])
        self.assertEqual(out['indexed_counts']['files'], 2)
        self.assertEqual(out['aggregate_status']['files']['status'], 'complete')
        with patch('palimpsest.project_overview.MAX_SQL_STEPS', 20_000_000), \
             patch('palimpsest.project_overview.OVERVIEW_TIMEOUT_SECONDS', 5):
            recovered = self.overview()
        self.assertTrue(recovered['aggregate_status_all_complete'])
        self.assertGreaterEqual(recovered['graph']['total'], 40000)
        self.assertEqual(recovered['aggregate_status']['graph_coverage']['status'], 'complete')
        self.assertIsInstance(recovered['graph']['coverage_by_language_edge_kind'], list)
        self.assertTrue(recovered['modules'])

    def test_deadline_marks_later_sections_incomplete_and_handler_is_cleared(self):
        from unittest.mock import patch
        with patch('palimpsest.project_overview.OVERVIEW_TIMEOUT_SECONDS', 1e-12):
            incomplete = self.overview()
        self.assertFalse(incomplete['aggregate_status_all_complete'])
        self.assertTrue(any(status['status'] == 'incomplete'
                            for status in incomplete['aggregate_status'].values()))
        self.assertTrue(incomplete['truncated'])
        healthy = self.overview()
        self.assertTrue(healthy['aggregate_status_all_complete'])
        self.assertEqual(healthy['indexed_counts']['files'], 2)
