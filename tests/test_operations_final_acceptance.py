"""Original #11/#48 boundaries, synthetic/offline; not deployment certification."""
from contextlib import ExitStack, contextmanager
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from contracts.operations import REGISTRY
from evaluation.metrics_contract import validate_metrics
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember
from palimpsest.tracing import NativeTracer


def count(payload, outcome):
    return next(row['value'] for row in payload['series']
                if row['name'] == 'retrieval_total' and row['labels'] == {'outcome': outcome})


class OperationsFinalAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())

    def trace_sink(self):
        captured = []
        tracer = NativeTracer(enabled=True)
        original = tracer.record
        tracer.record = lambda *args, **kwargs: captured.append(original(*args, **kwargs))
        self.service.tracer = tracer
        return captured

    def test_report_does_not_even_attempt_writes_or_suggested_repairs(self):
        store = self.service.store
        row = remember(self.service, 'SYNTHETIC_PRIVATE_CONTENT Cedar gateway', visibility='private')
        # Produce both supported repair suggestions without fabricating a backend.
        with store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_status='legacy',provenance_complete='0' WHERE id=?",
                       (row['id'],))
        with store._connection() as db:
            before = '\n'.join(db.iterdump())
        connection = store._connection
        denied = []
        writes = {getattr(sqlite3, 'SQLITE_' + name) for name in (
            'INSERT', 'UPDATE', 'DELETE', 'CREATE_TABLE', 'DROP_TABLE',
            'CREATE_INDEX', 'DROP_INDEX', 'CREATE_TRIGGER', 'DROP_TRIGGER',
            'ALTER_TABLE', 'ATTACH', 'DETACH')}

        def authorize(action, arg1, arg2, database, trigger):
            if action in writes:
                denied.append(action)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        @contextmanager
        def guarded_connection(write=False):
            self.assertFalse(write, 'report requested a write connection')
            with connection() as db:
                db.set_authorizer(authorize)
                try:
                    yield db
                finally:
                    # set_authorizer(None) is supported only in Python 3.11+.
                    # A shared read snapshot may outlive this guard.
                    db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)

        with patch.object(store, '_connection', guarded_connection), \
                patch.object(store, 'provenance_repair') as repair, \
                patch.object(self.service.research, 'forget_cleanup_process') as cleanup:
            report = self.service.dispatch('lifecycle_integrity', {}, principal=ACTOR)
            self.assertEqual(report, self.service.dispatch('lifecycle_integrity', {}, principal=ACTOR))
            repair.assert_not_called()
            cleanup.assert_not_called()
        self.assertEqual(denied, [], 'attempted writes must fail even if swallowed')
        self.assertFalse(report['automatic_mutation'])
        self.assertEqual(report['finding_count'], sum(report['counts'].values()))
        self.assertEqual(report['finding_count'], len(report['findings']))
        self.assertEqual(report['findings'], sorted(report['findings'],
                         key=lambda finding: (finding['reason_code'], finding['memory_id'])))
        operations = {finding['repair']['operation'] for finding in report['findings']}
        self.assertEqual(operations, {'provenance_repair', 'forget_cleanup_process'})
        self.assertTrue(operations <= set(REGISTRY))
        self.assertNotIn('SYNTHETIC_PRIVATE_CONTENT', json.dumps(report))
        with connection() as db:
            self.assertEqual(before, '\n'.join(db.iterdump()))

    def test_real_stale_suppression_has_redacted_final_outcome_observation(self):
        row = remember(self.service, 'SYNTHETIC_PRIVATE_CONTENT Cedar gateway', visibility='private')
        captured = self.trace_sink()
        layer = self.service.research
        before = validate_metrics(layer.observability_snapshot(trusted_local=True))
        supported = self.service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=ACTOR)
        self.assertEqual([item['id'] for item in supported['results']], [row['id']])
        stale = self.service.dispatch('stale_revalidate',
                                      {'id': row['id'], 'source_hash': 'SYNTHETIC_CHANGED_HASH'},
                                      principal=ACTOR)
        self.assertTrue(stale['stale_suppressed'])
        suppressed = self.service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=ACTOR)
        self.assertEqual(suppressed['results'], [])
        self.assertEqual(suppressed['retrieval_status'], 'insufficient_evidence')
        after = validate_metrics(layer.observability_snapshot(trusted_local=True))
        self.assertEqual({outcome: count(after, outcome) - count(before, outcome)
                          for outcome in ('supported', 'abstained', 'error')},
                         {'supported': 1, 'abstained': 1, 'error': 0})
        self.assertEqual(len(captured), 2)
        serialized = json.dumps([after, captured])
        for marker in ('SYNTHETIC_PRIVATE_CONTENT', 'Cedar gateway', 'SYNTHETIC_CHANGED_HASH',
                       row['id'], ACTOR.agent, ACTOR.workspace):
            self.assertNotIn(marker, serialized)
        # This certifies final-outcome privacy, NOT a stale-suppression counter.
        # The current wire schema has no dedicated stale event series.

    def test_rejected_limit_must_not_export_arbitrary_text_in_redacted_trace(self):
        # Fix verified: arbitrary-text limit no longer leaks into trace metadata.
        # expectedFailure removed; tracer sanitizes at the common metadata boundary.
        captured = self.trace_sink()
        marker = 'SYNTHETIC_SECRET_LIMIT_IDENTIFIER'
        before = self.service.research._metrics.snapshot()
        with self.assertRaises(ValueError):
            self.service.dispatch('search_hybrid', {'query': 'Cedar gateway', 'limit': marker},
                                  principal=ACTOR)
        after = validate_metrics(self.service.research._metrics.snapshot())
        self.assertEqual(count(after, 'error') - count(before, 'error'), 1)
        self.assertNotIn(marker, json.dumps(after))
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]['outcome'], 'error')
        self.assertNotIn('limit', captured[0])
        self.assertNotIn(marker, json.dumps(captured))


if __name__ == '__main__':
    unittest.main()
