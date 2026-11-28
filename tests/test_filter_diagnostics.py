"""Issue 25: disposable fixtures only; diagnostics never select record content."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.security import Principal
from palimpsest.service import Service
from palimpsest.store import Store


class FilterDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='diagnostics', workspace='w')
        self.service = Service(self.store, require_principal=True)
        self.admin = Principal('synthetic', 'owner', 'deploy', 'w', 'admin', 'credential')

    def fact(self, **kwargs):
        kwargs.setdefault("owner_agent", "owner")
        kwargs.setdefault("owner_deployment", "deploy")
        row = self.store.remember('MARKER_EXCLUDED_TEXT nebula', 'MARKER_SOURCE', **kwargs)
        self.store.provenance_repair(row['id'], user_confirmed=True)
        return row

    def report(self, **args):
        return self.service.dispatch('retrieval_diagnostics', args, principal=self.admin)

    def dump(self, exclude_audit=False):
        with self.store._connection() as db:
            return '\n'.join(line for line in db.iterdump() if not exclude_audit or
                             not any(name in line for name in ('audit_events', 'audit_chain', 'sqlite_sequence')))

    def test_authorization_is_explicit_on_service_and_store(self):
        for principal in (None, Identity('owner', 'deploy', 'w'),
                          Principal('p', 'owner', 'deploy', 'w', 'agent', 'c'),
                          Principal('p', 'owner', 'deploy', 'w', 'read-write', 'c'),
                          Principal('p', 'owner', 'deploy', 'elsewhere', 'admin', 'c')):
            with self.subTest(principal=principal):
                with self.assertRaises(PermissionError):
                    self.service.dispatch('retrieval_diagnostics', {}, principal=principal)
                with self.assertRaises(PermissionError):
                    self.store.retrieval_diagnostics(principal=principal)
        with self.assertRaises(PermissionError):
            Service(self.store).dispatch('retrieval_diagnostics', {})
        self.assertEqual(self.report(), self.store.retrieval_diagnostics(trusted_local=True))

    def test_cross_scope_counts_and_truncation_are_invariant(self):
        self.fact()
        before = self.report(scan_limit=1)
        for visibility in ('private', 'agent'):
            self.fact(visibility=visibility, owner_agent='other', owner_deployment='deploy')
            self.fact(visibility=visibility, owner_agent='owner', owner_deployment='elsewhere')
        for namespace, workspace in (('other', 'w'), ('diagnostics', 'other')):
            other = Store(self.path, namespace=namespace, workspace=workspace, initialize=False)
            other.remember('MARKER_CROSS_SCOPE', 'test')
        self.assertEqual(self.report(scan_limit=1), before)
        self.fact(visibility='private', owner_agent='owner', owner_deployment='deploy')
        result = self.report(scan_limit=1)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['scoped_scanned'], 1)
        self.assertEqual(result['truncation_reasons'], ['scan_limit'])

    def test_real_retrieval_fixtures_and_sequential_stage_counts(self):
        good = self.fact()
        secret = self.fact(category='secret')
        inactive = self.fact()
        future = self.fact(t_valid='2999-01-01')
        preference = self.fact(memory_type='preference', preference_state='expired')
        canary = self.fact()
        operational = self.fact(category='operational')
        unsupported = self.fact()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET status='tombstoned' WHERE id=?", (inactive['id'],))
            db.execute("UPDATE memories SET source='canary' WHERE id=?", (canary['id'],))
            db.execute("UPDATE memories SET support_score='0.1',provenance_complete='0',stale_status='unverifiable',conflict_status='unresolved' WHERE id=?", (unsupported['id'],))
        report = self.report(prefetch=True)
        self.assertEqual(report['scoped_scanned'], 8)
        expected = [('state', 'inactive_state'), ('temporal', 'temporal_ineligible'),
                    ('category', 'permanently_ineligible'), ('preference', 'inactive_preference'),
                    ('source', 'canary'), ('prefetch', 'prefetch_operational')]
        remaining = 8
        for stage, reason in expected:
            value = report['stages'][stage]
            self.assertEqual(value['input'], remaining)
            self.assertEqual(value['rejected'], 1)
            self.assertEqual(value['reasons'][reason], 1)
            remaining -= 1
        support = report['stages']['support']
        self.assertEqual((support['input'], support['rejected'], support['passed']), (2, 1, 1))
        self.assertEqual(sum(support['reasons'].values()), 4)
        self.assertEqual(report['policy_eligible'], 1)
        results = self.store.search('nebula', principal=self.admin, prefetch=True)
        self.assertEqual([row['id'] for row in results], [good['id']])
        for row in (secret, inactive, future, preference, canary, operational, unsupported):
            self.assertNotIn(row['id'], json.dumps(report))
        for marker in ('MARKER_EXCLUDED_TEXT', 'MARKER_SOURCE', 'nebula'):
            self.assertNotIn(marker, json.dumps(report))
        # Query sampling is now explicitly admin-only; selectors/content remain refused.
        query_report = self.report(query='nebula', prefetch=True)
        self.assertEqual(query_report['returned_count'], 1)
        self.assertEqual(query_report['stages']['category']['rejected'], 1)
        self.assertNotIn('MARKER', json.dumps(query_report))
        for key in ('id', 'category', 'include_content', 'workspace', 'principal', 'trusted_local'):
            with self.assertRaises(ValueError):
                self.report(**{key: 'MARKER_NEVER_LOG'})
        self.assertNotIn('MARKER_NEVER_LOG', json.dumps(self.store.audit_list()))

    def test_audit_is_strict_atomic_and_only_read_state_is_touched(self):
        self.fact()
        before = self.dump(exclude_audit=True)
        self.report()
        self.assertEqual(before, self.dump(exclude_audit=True))
        events = self.store.audit_list(operation='retrieval_diagnostics')
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['outcome'], 'ok')
        self.assertNotIn('MARKER', json.dumps(events))
        before = self.dump()
        original = self.store.audit_event
        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError('synthetic audit failure')
        with patch.object(self.store, 'audit_event', side_effect=fail):
            with self.assertRaises(RuntimeError):
                self.report()
        self.assertEqual(before, self.dump())
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.report()
                raise RuntimeError('outer rollback')
        self.assertEqual(before, self.dump())
        readonly = Store(self.path, namespace='diagnostics', workspace='w', read_only=True)
        with self.assertRaises(PermissionError):
            readonly.retrieval_diagnostics(principal=self.admin)
        self.assertEqual(before, self.dump())

    def test_bounds_and_metadata_only_sql(self):
        self.fact(category='secret')
        for value in (True, 0, -1, 1001, '1', None):
            with self.assertRaises(ValueError):
                self.report(scan_limit=value)
        for value in (0, 'yes', None):
            with self.assertRaises(ValueError):
                self.report(prefetch=value)
        queries = []
        with self.store.transaction() as db:
            db.set_trace_callback(queries.append)
            self.report()
            db.set_trace_callback(None)
        selects = [q.lower() for q in queries if q.lstrip().lower().startswith('select') and 'memories' in q.lower()]
        self.assertTrue(selects)
        for query in selects:
            self.assertNotIn('content', query)
            self.assertNotIn('m.*', query)
        report = self.report()
        self.assertFalse(report['truncated'])
        self.assertEqual(report['coverage'], 'scoped_policy_inventory_not_query_replay')
        self.assertIn('query_support', report['not_evaluated'])


    def test_work_cap_is_fail_closed_audited_and_does_not_break_outer_state(self):
        self.fact()
        before = self.dump(exclude_audit=True)
        with patch('palimpsest.filter_diagnostics.MAX_SQL_STEPS', 1):
            with self.assertRaisesRegex(ValueError, 'work limit exceeded'):
                self.report()
        self.assertEqual(before, self.dump(exclude_audit=True))
        events = self.store.audit_list(operation='retrieval_diagnostics')
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['outcome'], 'error')
        # A failed SELECT must not lose the caller's pending writes or leave a
        # connection progress handler installed. Error audit joins this savepoint.
        before = self.dump()
        with self.assertRaisesRegex(RuntimeError, 'outer rollback'):
            with self.store.transaction() as db:
                db.execute("UPDATE memories SET category='operational'")
                with patch('palimpsest.filter_diagnostics.MAX_SQL_STEPS', 1):
                    with self.assertRaisesRegex(ValueError, 'work limit exceeded'):
                        self.report()
                self.assertTrue(db.in_transaction)
                self.assertEqual(db.execute('SELECT category FROM memories').fetchone()[0], 'operational')
                self.assertEqual(self.report()['scoped_scanned'], 1)
                raise RuntimeError('outer rollback')
        self.assertEqual(before, self.dump())

    def test_malformed_metadata_never_serializes_stored_values(self):
        row = self.fact()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET support_score=? WHERE id=?", ('MARKER_PRIVATE_VALUE' * 1000, row['id']))
        with self.assertRaises(ValueError) as caught:
            self.report()
        self.assertEqual(str(caught.exception), 'invalid diagnostic policy metadata')
        self.assertNotIn('MARKER', json.dumps(self.store.audit_list(operation='retrieval_diagnostics')))
        self.assertEqual(self.store.audit_list(operation='retrieval_diagnostics')[0]['outcome'], 'error')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET support_score='0.8',rejection_reason='MARKER_STORED_REASON',filtered_reason='MARKER_FILTERED_REASON',stale_status='MARKER_STALE',conflict_status='MARKER_CONFLICT' WHERE id=?", (row['id'],))
        result = self.report()
        self.assertEqual(result['policy_eligible'], 0)
        self.assertEqual(result['stages']['support']['reasons']['stale_unverifiable'], 1)
        self.assertEqual(self.store.search('nebula', principal=self.admin), [])
        self.assertNotIn('MARKER', json.dumps(result))

    def test_denial_is_audited_before_any_memory_select_and_fails_closed(self):
        queries = []
        with self.store.transaction() as db:
            db.set_trace_callback(queries.append)
            with self.assertRaises(PermissionError):
                self.store.retrieval_diagnostics()
            db.set_trace_callback(None)
        self.assertFalse(any('FROM memories' in query for query in queries))
        self.assertEqual(self.store.audit_list(operation='retrieval_diagnostics')[0]['outcome'], 'denied')
        before = self.dump()
        with patch.object(self.store, 'audit_event', side_effect=RuntimeError('audit unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'audit unavailable'):
                self.store.retrieval_diagnostics()
        self.assertEqual(before, self.dump())

    def test_retention_historical_corrections_and_permanent_exclusions(self):
        first = self.fact(t_valid='2020-01-01')
        second = self.store.correct(first['id'], 'MARKER_NEW_VALUE nebula', 'test', t_valid='2030-01-01')
        self.store.provenance_repair(second['id'], user_confirmed=True)
        self.fact(category='secret', t_valid='2020-01-01')
        expiring = self.fact(t_valid='2020-01-01')
        self.service.dispatch('set_retention', {'fact_id': expiring['id'], 'expires_at': '2025-01-01', 'policy': 'suppress'}, principal=self.admin)
        for instant, eligible in (('2024-01-01', 2), ('2025-01-01', 1), ('2031-01-01', 1)):
            with self.subTest(as_of=instant):
                report = self.report(as_of=instant)
                self.assertEqual(report['policy_eligible'], eligible)
                self.assertEqual(report['stages']['category']['reasons']['permanently_ineligible'], 1)
                retrieved = self.store.search('nebula', principal=self.admin, as_of=instant)
                self.assertEqual(len(retrieved), eligible)
                self.assertNotIn('MARKER', json.dumps(report))


    def test_thousand_row_scan_bound_and_authorized_lookahead(self):
        first = self.fact()
        with self.store._connection(write=True) as db:
            db.executemany('''INSERT INTO memories
                (id,namespace,workspace,content,source,category,t_valid,support_score,provenance_complete)
                SELECT ?,namespace,workspace,content,source,category,t_valid,support_score,provenance_complete
                FROM memories WHERE id=?''',
                [(f'synthetic-bounded-{i}', first['id']) for i in range(1001)])
        # Cloning completeness is not evidence. Explicitly accept only these
        # synthetic positive controls before asserting the scan boundary.
        with self.store.transaction():
            for i in range(1001):
                self.store.provenance_repair(f'synthetic-bounded-{i}',
                    source_ref='tests/test_filter_diagnostics.py', user_confirmed=True)
        result = self.report(scan_limit=1000)
        self.assertEqual(result['scoped_scanned'], 1000)
        self.assertEqual(result['policy_eligible'], 1000)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['truncation_reasons'], ['scan_limit'])
        self.assertNotIn('MARKER', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
