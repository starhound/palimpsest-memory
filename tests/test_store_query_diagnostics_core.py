"""Real Store producer acceptance: isolated synthetic data, no fake retriever."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import filter_diagnostics as diagnostics
from palimpsest.security import Principal
from palimpsest.store import Store


class StoreQueryDiagnosticsCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='diagnostics-core', workspace='w')
        self.admin = Principal('synthetic', 'owner', 'deploy', 'w', 'admin', 'credential')

    def fact(self, content='nebula calibration', **kwargs):
        kwargs.setdefault('owner_agent', 'owner')
        kwargs.setdefault('owner_deployment', 'deploy')
        row = self.store.remember(content, 'MARKER_SOURCE', **kwargs)
        self.store.provenance_repair(row['id'], user_confirmed=True)
        return row

    def report(self, query='nebula', **kwargs):
        return self.store.retrieval_diagnostics(query=query, principal=self.admin, **kwargs)

    def test_real_query_specific_counts_and_irrelevant_inventory(self):
        self.fact()
        self.fact('quasar MARKER_SECRET', category='secret')
        nebula = self.report()
        quasar = self.report('quasar')
        self.assertEqual(nebula['returned_count'], 1)
        self.assertEqual(quasar['stages']['category']['rejected'], 1)
        self.assertEqual(quasar['returned_count'], 0)
        self.fact('unrelated inventory', category='secret')
        self.assertEqual(self.report(), nebula)
        self.assertNotIn('MARKER', json.dumps(quasar))

    def test_sequential_sql_gates_support_and_limit_match_real_search(self):
        good = self.fact()
        bad = [self.fact(category='secret'), self.fact(), self.fact(t_valid='2999-01-01'),
               self.fact(memory_type='preference', preference_state='expired'), self.fact(),
               self.fact(category='operational'), self.fact()]
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET status='tombstoned' WHERE id=?", (bad[1]['id'],))
            db.execute("UPDATE memories SET source='canary' WHERE id=?", (bad[4]['id'],))
            db.execute("UPDATE memories SET support_score='0.1', provenance_complete='0', stale_status='unverifiable', conflict_status='unresolved' WHERE id=?", (bad[6]['id'],))
        result = self.report(prefetch=True)
        self.assertEqual(result['scoped_scanned'], 8)
        for stage in ('state', 'temporal', 'category', 'preference', 'source', 'prefetch', 'support'):
            self.assertEqual(result['stages'][stage]['rejected'], 1, stage)
        self.assertEqual(sum(result['stages']['support']['reasons'].values()), 4)
        self.assertEqual(result['returned_count'], 1)
        self.assertEqual([r['id'] for r in self.store.search('nebula', prefetch=True, principal=self.admin)], [good['id']])
        self.fact()
        limited = self.report(prefetch=True, limit=1)
        self.assertEqual(limited['stages']['result_limit']['rejected'], 1)
        self.assertFalse(limited['truncated'])
        for row in [good, *bad]:
            self.assertNotIn(row['id'], json.dumps(result))

    def test_hidden_corpus_cannot_change_sample_or_lookahead(self):
        self.fact()
        before = self.report(scan_limit=1, limit=1)
        for visibility in ('private', 'agent'):
            self.fact('nebula MARKER_PRIVATE', visibility=visibility, owner_agent='other')
            self.fact('nebula MARKER_DEPLOYMENT', visibility=visibility, owner_deployment='other')
        for namespace, workspace in (('other', 'w'), ('diagnostics-core', 'other')):
            other = Store(self.path, namespace=namespace, workspace=workspace, initialize=False)
            other.remember('nebula MARKER_SCOPE', 'test')
        self.assertEqual(self.report(scan_limit=1, limit=1), before)
        self.fact(visibility='private')
        self.assertTrue(self.report(scan_limit=1, limit=1)['truncated'])
        self.assertNotIn('MARKER', json.dumps(self.report()))

    def test_negative_predicate_and_stopword_stream(self):
        self.fact('Nebula uses SQLite storage')
        result = self.report('Nebula uses PostgreSQL')
        self.assertEqual(result['returned_count'], 0)
        self.assertEqual(result['stages']['query_support']['rejected'], 1)
        self.assertEqual(self.store.search('Nebula uses PostgreSQL', principal=self.admin), [])
        empty = self.report('the and or')
        self.assertEqual(empty['scoped_scanned'], 0)
        self.assertTrue(all(s['input'] == 0 for s in empty['stages'].values()))

    def test_auth_audit_readonly_rollback_and_work_budget(self):
        self.fact()
        before = self.store.search('nebula', principal=self.admin)
        with self.assertRaises(PermissionError):
            self.store.retrieval_diagnostics(query='nebula')
        with self.assertRaises(PermissionError):
            self.store.retrieval_diagnostics(query='nebula', principal=Principal('p', 'a', 'd', 'w', 'agent', 'c'), trusted_local=True)
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with self.store.transaction():
                self.report()
                raise RuntimeError('rollback')
        events = self.store.audit_list(operation='retrieval_diagnostics')
        self.assertTrue(all(e['outcome'] == 'denied' for e in events))
        with patch.object(diagnostics, 'MAX_SQL_STEPS', 100):
            with self.assertRaisesRegex(diagnostics.DiagnosticError, 'work limit exceeded'):
                self.report()
        self.assertEqual(self.report()['returned_count'], 1)
        self.assertEqual(self.store.search('nebula', principal=self.admin), before)
        readonly = Store(self.path, namespace='diagnostics-core', workspace='w', read_only=True)
        with self.assertRaises(PermissionError):
            readonly.retrieval_diagnostics(query='nebula', principal=self.admin)
        self.assertNotIn('nebula', json.dumps(self.store.audit_list(operation='retrieval_diagnostics')))

    def test_prefix_lexical_rejection_and_canonical_aliases(self):
        self.fact('calibration archive')
        report = self.report('calib')
        self.assertEqual(report['scoped_scanned'], 1)
        self.assertEqual(report['stages']['lexical']['rejected'], 1)
        self.assertEqual(self.store.search('calib', principal=self.admin), [])
        self.fact('Nebula uses SQLite storage')
        self.assertEqual(self.report('Nebula uses sqlite3')['returned_count'], 1)

    def test_historical_corrections_retention_and_permanent_gates(self):
        first = self.fact(t_valid='2020-01-01')
        second = self.store.correct(first['id'], 'nebula corrected', 'test', t_valid='2030-01-01')
        self.store.provenance_repair(second['id'], user_confirmed=True)
        self.fact(category='secret', t_valid='2020-01-01')
        expiring = self.fact(t_valid='2020-01-01')
        from palimpsest.service import Service
        Service(self.store).dispatch('set_retention', {'fact_id': expiring['id'],
            'expires_at': '2025-01-01', 'policy': 'suppress'})
        for instant, expected in (('2024-01-01', 2), ('2025-01-01', 1), ('2031-01-01', 1)):
            with self.subTest(instant=instant):
                report = self.report(as_of=instant)
                self.assertEqual(report['returned_count'], expected)
                self.assertEqual(report['stages']['category']['rejected'], 1)
                self.assertEqual(len(self.store.search('nebula', as_of=instant, principal=self.admin)), expected)

    def test_freshness_uses_one_effective_instant_and_actual_policy(self):
        from palimpsest.freshness import FreshnessPolicy
        self.fact(t_valid='2020-01-01')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET created_at='2020-01-01'")
        self.store.freshness_policy = FreshnessPolicy({'version': 'synthetic', 'rules': [
            {'category': '*', 'suppress_after_days': 10}]})
        for instant, expected in (('2020-01-02', 1), ('2020-01-11', 0)):
            report = self.report(as_of=instant)
            self.assertEqual(report['returned_count'], expected)
            self.assertEqual(report['stages']['freshness']['reasons']['freshness_expired'], 1 - expected)
            self.assertEqual(len(self.store.search('nebula', as_of=instant, principal=self.admin)), expected)

    def test_success_has_only_audit_writes_and_audit_failure_is_atomic(self):
        self.fact()
        def dump(exclude_audit=False):
            with self.store._connection() as db:
                return '\n'.join(line for line in db.iterdump() if not exclude_audit or
                                 not any(name in line for name in ('audit_events', 'audit_chain', 'sqlite_sequence')))
        before = dump(True)
        with patch.object(diagnostics, '_inventory', side_effect=AssertionError('inventory fallback')):
            with patch.object(self.store, 'search', side_effect=AssertionError('second retriever')):
                self.assertEqual(self.report()['returned_count'], 1)
        self.assertEqual(dump(True), before)
        before = dump()
        original = self.store.audit_event
        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise diagnostics.DiagnosticError('synthetic audit failure')
        with patch.object(self.store, 'audit_event', side_effect=fail) as audit:
            with self.assertRaisesRegex(diagnostics.DiagnosticError, 'synthetic audit failure'):
                self.report()
            self.assertEqual(audit.call_count, 1)
        self.assertEqual(dump(), before)

    def test_version_and_relation_refusal_and_no_sql_gate_excluded_text_load(self):
        secret = self.fact('nebula MARKER_EXCLUDED', category='secret')
        queries = []
        with self.store.transaction() as db:
            db.set_trace_callback(queries.append)
            self.report()
            db.set_trace_callback(None)
        self.assertFalse(any('SELECT m.content' in q or 'SELECT m.id, m.content' in q for q in queries))
        self.assertNotIn(secret['id'], json.dumps(self.report()))
        with self.assertRaises(diagnostics.DiagnosticError):
            self.store._search_with_filter_diagnostics('nebula', observer=None, scan_limit=1,
                limit=1, prefetch=False, as_of=None, principal=self.admin, version='unknown')
        with self.assertRaisesRegex(diagnostics.DiagnosticError, 'no counts available'):
            self.report('Who owns Nebula and which team is the owner in?')

    def test_payload_and_metadata_failures_never_leak_or_release_partial_counts(self):
        row = self.fact()
        for column, value in (('support_score', 'MARKER_PRIVATE'), ('content', 'nebula ' + 'MARKER' * 12000)):
            with self.store._connection(write=True) as db:
                db.execute(f'UPDATE memories SET {column}=? WHERE id=?', (value, row['id']))
            with self.assertRaises(diagnostics.DiagnosticError) as caught:
                self.report()
            self.assertNotIn('MARKER', str(caught.exception))
            with self.store._connection(write=True) as db:
                db.execute("UPDATE memories SET support_score=1, content='nebula calibration' WHERE id=?", (row['id'],))
        self.assertNotIn('MARKER', json.dumps(self.store.audit_list(operation='retrieval_diagnostics')))
        self.assertEqual(self.report()['returned_count'], 1)

    def test_service_contract_routes_real_query_and_preserves_inventory(self):
        from palimpsest.service import Service
        self.fact()
        service = Service(self.store, require_principal=True)
        self.assertEqual(service.dispatch('retrieval_diagnostics', {}, principal=self.admin)['version'],
                         'filter-diagnostics-v1')
        result = service.dispatch('retrieval_diagnostics', {'query': 'nebula', 'limit': 1}, principal=self.admin)
        self.assertEqual(result['version'], 'filter-diagnostics-query-v1')
        self.assertEqual(result['returned_count'], 1)
        self.assertEqual(result, self.report(limit=1))
        self.assertNotIn('MARKER', json.dumps(self.store.audit_list(operation='retrieval_diagnostics')))


    def test_real_maximum_sample_and_no_refill_after_policy_rejection(self):
        first = self.fact(category='secret')
        with self.store._connection(write=True) as db:
            db.executemany('''INSERT INTO memories
                (id,namespace,workspace,content,source,category,t_valid,support_score,provenance_complete)
                SELECT ?,namespace,workspace,content,source,category,t_valid,support_score,provenance_complete
                FROM memories WHERE id=?''', [(f'synthetic-{i}', first['id']) for i in range(1001)])
        report = self.report(scan_limit=1000)
        self.assertEqual(report['scoped_scanned'], 1000)
        self.assertTrue(report['truncated'])
        self.assertEqual(report['stages']['category']['rejected'], 1000)
        self.assertEqual(report['returned_count'], 0)
        self.fact()
        report = self.report(scan_limit=1, limit=1)
        self.assertEqual(report['scoped_scanned'], 1)
        self.assertEqual(report['returned_count'], 0)
        self.assertTrue(report['truncated'])

    def test_missing_hook_still_fails_closed_and_authorization_precedes_read(self):
        with patch.object(self.store, '_search_with_filter_diagnostics', None):
            with self.assertRaisesRegex(diagnostics.DiagnosticError, 'hook unavailable'):
                self.report()
        queries = []
        with self.store.transaction() as db:
            db.set_trace_callback(queries.append)
            with self.assertRaises(PermissionError):
                self.store.retrieval_diagnostics(query='MARKER_QUERY', scan_limit='invalid')
            db.set_trace_callback(None)
        self.assertFalse(any('FROM memories' in q for q in queries))
        self.assertNotIn('MARKER', json.dumps(self.store.audit_list(operation='retrieval_diagnostics')))


if __name__ == '__main__':
    unittest.main()
