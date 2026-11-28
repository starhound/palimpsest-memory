"""Counts protocol tests, not evidence of live retrieval instrumentation."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import filter_diagnostics as diagnostics
from palimpsest.security import Principal
from palimpsest.store import Store


class QueryFilterCountTests(unittest.TestCase):
    def collector(self, count=3, truncated=False, scan_limit=200, limit=5):
        collector = diagnostics.QueryFilterCounts(scan_limit, limit)
        collector.begin(count, truncated=truncated)
        return collector

    def complete(self, collector):
        for name, _ in diagnostics.QUERY_STAGES[len(collector.stages):]:
            collector.stage(name, 0, {})
        return collector.result()

    def test_sequential_counts_and_support_overlap(self):
        collector = self.collector(6)
        collector.stage('state', 1, {'inactive_state': 1})
        for name in ('temporal', 'category', 'preference', 'source', 'prefetch', 'lexical'):
            collector.stage(name, 0, {})
        collector.stage('support', 2, {'support_below_threshold': 2, 'provenance_incomplete': 1})
        result = self.complete(collector)
        self.assertEqual(result['stages']['support']['input'], 5)
        self.assertEqual(result['stages']['support']['passed'], 3)
        self.assertEqual(result['returned_count'], 3)
        self.assertEqual(result['coverage'], 'query_direct_fts_policy_sample')
        self.assertEqual(result['overlapping_reason_stages'], ['support'])
        self.assertFalse(result['content_included'])

    def test_fixed_schema_zero_query_and_detached_results(self):
        collector = self.collector(0)
        first = self.complete(collector)
        self.assertEqual(first['returned_count'], 0)
        self.assertEqual(len(first['stages']), len(diagnostics.QUERY_STAGES))
        first['stages']['state']['reasons']['inactive_state'] = 999
        self.assertEqual(collector.result()['stages']['state']['reasons']['inactive_state'], 0)

    def test_missing_duplicate_out_of_order_and_unknown_events_poison_result(self):
        for name in ('category', 'MARKER_PRIVATE', 'support'):
            collector = self.collector()
            with self.assertRaisesRegex(diagnostics.DiagnosticError, '^invalid diagnostic count event$'):
                collector.stage(name, 0, {})
            with self.assertRaises(diagnostics.DiagnosticError):
                collector.result()
        collector = self.collector()
        with self.assertRaises(diagnostics.DiagnosticError):
            collector.result()
        with self.assertRaises(diagnostics.DiagnosticError):
            self.complete(collector)

    def test_bounds_boolean_and_arbitrary_reason_values_never_escape(self):
        for value in (True, -1, 1001, 'MARKER', None):
            with self.assertRaises(diagnostics.DiagnosticError):
                diagnostics.QueryFilterCounts(value, 5)
        for rejected, reasons in ((True, {}), (4, {'inactive_state': 4}),
                                  (1, {'MARKER': 1}), (1, {'inactive_state': 'MARKER'}),
                                  (1, {}), (0, {'inactive_state': 1}),
                                  (1, {'inactive_state': True})):
            collector = self.collector()
            with self.assertRaises(diagnostics.DiagnosticError) as caught:
                collector.stage('state', rejected, reasons)
            self.assertNotIn('MARKER', str(caught.exception))
            with self.assertRaises(diagnostics.DiagnosticError):
                collector.result()

    def test_sample_and_result_limits_are_distinct(self):
        collector = self.collector(3, truncated=True, scan_limit=3, limit=2)
        for name, _ in diagnostics.QUERY_STAGES[:-1]:
            collector.stage(name, 0, {})
        collector.stage('result_limit', 1, {'result_limit': 1})
        result = collector.result()
        self.assertTrue(result['truncated'])
        self.assertEqual(result['truncation_reasons'], ['scan_limit'])
        self.assertEqual(result['returned_count'], 2)
        with self.assertRaises(diagnostics.DiagnosticError):
            self.complete(self.collector(3, limit=2))
        with self.assertRaises(diagnostics.DiagnosticError):
            self.collector(4, scan_limit=3)

    def test_duplicate_begin_stage_and_terminal_events_poison_stream(self):
        collector = self.collector()
        with self.assertRaises(diagnostics.DiagnosticError):
            collector.begin(3, truncated=False)
        collector = self.collector()
        collector.stage('state', 0, {})
        with self.assertRaises(diagnostics.DiagnosticError):
            collector.stage('state', 0, {})
        collector = self.collector()
        self.complete(collector)
        with self.assertRaises(diagnostics.DiagnosticError):
            collector.stage('result_limit', 0, {})
        with self.assertRaises(diagnostics.DiagnosticError):
            collector.result()


class QueryFilterBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'synthetic.db', namespace='n', workspace='w')
        self.admin = Principal('p', 'owner', 'deploy', 'w', 'admin', 'c')

    def call(self, **kwargs):
        kwargs.setdefault('principal', self.admin)
        return diagnostics.diagnose_query(self.store, 'MARKER_QUERY nebula', **kwargs)

    def events(self):
        return self.store.audit_list(operation='retrieval_diagnostics')

    def hook(self, query, *, observer, scan_limit, limit, prefetch, as_of, principal, version):
        # Synthetic protocol producer only. Deliberately does not implement search.
        self.assertEqual(version, diagnostics.QUERY_VERSION)
        self.assertIs(principal, self.admin)
        observer.begin(2, truncated=False)
        for name, _ in diagnostics.QUERY_STAGES:
            observer.stage(name, 0, {})

    @patch.object(Store, '_search_with_filter_diagnostics', None)
    def test_current_store_missing_hook_refuses_without_search_or_inventory(self):
        with patch.object(self.store, 'search', side_effect=AssertionError('competing retriever')):
            with patch.object(diagnostics, '_inventory', side_effect=AssertionError('inventory fallback')):
                with self.assertRaisesRegex(diagnostics.DiagnosticError, 'canonical query diagnostic hook unavailable'):
                    self.call()
        self.assertEqual(self.events()[0]['outcome'], 'error')
        self.assertNotIn('MARKER', json.dumps(self.events()))

    def test_authorization_precedes_hook_discovery_and_validation(self):
        for principal in (None, Principal('p', 'owner', 'deploy', 'w', 'agent', 'c'),
                          Principal('p', 'owner', 'deploy', 'wrong', 'admin', 'c')):
            with self.assertRaises(PermissionError):
                self.call(principal=principal, scan_limit='MARKER')
        self.assertTrue(all(row['outcome'] == 'denied' for row in self.events()))
        with self.assertRaises(PermissionError):
            self.call(principal=Principal('p', 'owner', 'deploy', 'w', 'agent', 'c'), trusted_local=True)

    def test_synthetic_hook_counts_only_and_payload_free_audit(self):
        with patch.object(self.store, '_search_with_filter_diagnostics', self.hook, create=True):
            result = self.call()
        self.assertEqual(result['returned_count'], 2)
        self.assertNotIn('MARKER', json.dumps(result) + json.dumps(self.events()))
        self.assertEqual([row['outcome'] for row in self.events()], ['ok'])

    def test_invalid_query_options_safe_and_audited(self):
        for args in ({'scan_limit': True}, {'limit': 1001}, {'prefetch': 1},
                     {'as_of': 'MARKER'}, {'as_of': '2026-99-99'}, {'limit': 201, 'scan_limit': 200}):
            with self.assertRaises(diagnostics.DiagnosticError) as caught:
                self.call(**args)
            self.assertNotIn('MARKER', str(caught.exception))
        for query in ('', ' ' * 5, 'x' * 8193, '\ud800', None):
            with self.assertRaises(diagnostics.DiagnosticError):
                diagnostics.diagnose_query(self.store, query, principal=self.admin)
        self.assertTrue(all(row['outcome'] == 'error' for row in self.events()))

    def test_partial_malformed_or_payload_returning_hook_never_releases_counts(self):
        def incomplete(query, **kwargs):
            kwargs['observer'].begin(2, truncated=False)
        def payload(query, **kwargs):
            self.hook(query, **kwargs)
            return [{'id': 'MARKER_ID', 'content': 'MARKER_PRIVATE'}]
        def failure(query, **kwargs):
            raise RuntimeError('MARKER_PRIVATE_BACKEND')
        def diagnostic_failure(query, **kwargs):
            raise diagnostics.DiagnosticError('MARKER_PRIVATE_BACKEND')
        for hook in (incomplete, payload, failure, diagnostic_failure):
            with patch.object(self.store, '_search_with_filter_diagnostics', hook, create=True):
                with self.assertRaises(diagnostics.DiagnosticError) as caught:
                    self.call()
                self.assertNotIn('MARKER', str(caught.exception))
        self.assertTrue(all(row['outcome'] == 'error' for row in self.events()))

    def test_audit_failure_and_outer_rollback(self):
        with patch.object(self.store, '_search_with_filter_diagnostics', self.hook, create=True):
            with patch.object(self.store, 'audit_event', side_effect=RuntimeError('audit unavailable')) as audit:
                with self.assertRaisesRegex(RuntimeError, 'audit unavailable'):
                    self.call()
                self.assertEqual(audit.call_count, 1)
            self.assertEqual(self.events(), [])
            with self.assertRaisesRegex(RuntimeError, 'outer rollback'):
                with self.store.transaction():
                    self.call()
                    raise RuntimeError('outer rollback')
            self.assertEqual(self.events(), [])

    def test_diagnostic_typed_audit_failure_is_not_retried(self):
        with patch.object(self.store, '_search_with_filter_diagnostics', self.hook, create=True):
            with patch.object(self.store, 'audit_event', side_effect=diagnostics.DiagnosticError('audit unavailable')) as audit:
                with self.assertRaisesRegex(diagnostics.DiagnosticError, 'audit unavailable'):
                    self.call()
                self.assertEqual(audit.call_count, 1)

    def test_inventory_diagnostic_typed_audit_failure_is_not_retried(self):
        with patch.object(self.store, 'audit_event', side_effect=diagnostics.DiagnosticError('audit unavailable')) as audit:
            with self.assertRaisesRegex(diagnostics.DiagnosticError, 'audit unavailable'):
                self.store.retrieval_diagnostics(principal=self.admin)
            self.assertEqual(audit.call_count, 1)

    def test_readonly_refuses_even_with_synthetic_hook(self):
        readonly = Store(self.store._path, namespace='n', workspace='w', read_only=True)
        with patch.object(readonly, '_search_with_filter_diagnostics', self.hook, create=True):
            with self.assertRaises(PermissionError):
                diagnostics.diagnose_query(readonly, 'nebula', principal=self.admin)
        self.assertEqual(self.events(), [])

    def test_sql_budget_refuses_and_preserves_pending_transaction(self):
        def expensive(query, **kwargs):
            with self.store._connection() as db:
                db.execute('WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<10000) SELECT sum(x) FROM n').fetchone()
        with patch.object(self.store, '_search_with_filter_diagnostics', expensive, create=True):
            with self.store.transaction() as db:
                with patch.object(diagnostics, 'MAX_SQL_STEPS', 100):
                    with self.assertRaisesRegex(diagnostics.DiagnosticError, 'work limit exceeded'):
                        self.call()
                self.assertTrue(db.in_transaction)
                self.assertEqual(db.execute('SELECT 1').fetchone()[0], 1)
        self.assertEqual(self.events()[0]['outcome'], 'error')


    def test_hook_cannot_swallow_sql_work_limit_and_release_counts(self):
        import sqlite3
        def swallowed(query, **kwargs):
            with self.store._connection() as db:
                try:
                    db.execute('WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<10000) SELECT sum(x) FROM n').fetchone()
                except sqlite3.OperationalError:
                    pass
            self.hook(query, **kwargs)
        with patch.object(self.store, '_search_with_filter_diagnostics', swallowed, create=True):
            with patch.object(diagnostics, 'MAX_SQL_STEPS', 100):
                with self.assertRaisesRegex(diagnostics.DiagnosticError, 'work limit exceeded'):
                    self.call()
        self.assertEqual(self.events()[0]['outcome'], 'error')


if __name__ == '__main__':
    unittest.main()
