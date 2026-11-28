"""Service-boundary observations on synthetic, offline databases only."""
from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from contracts.operations import ContractError, ContractPermissionError, IdempotencyConflict
from evaluation.offline import ACTOR, OTHER, fixture_service, isolated_environment, remember
from tests.test_runtime_observability import value


class ServiceObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())
        self.metrics = self.service.research._metrics
        self.row = remember(self.service, 'PRIVATE_MEMORY Cedar gateway owner is Mira', visibility='private')

    def count(self, outcome):
        return value(self.metrics.snapshot(), 'retrieval_total', outcome=outcome)

    def lifecycle(self, operation):
        return self.metrics.lifecycle_snapshot()[operation]

    def test_all_actual_retrieval_routes_count_once(self):
        routes = [('search', {}), ('search_hybrid', {}),
                  ('search_hybrid', {'overlap_start': '2025-01-01T00:00:00Z'}),
                  ('search_page', {}), ('embedding_search', {})]
        for operation, extra in routes:
            for query, outcome in [('Cedar gateway', 'supported'), ('qqzzxxnomatch', 'abstained')]:
                before = {key: self.count(key) for key in ('supported', 'abstained', 'error')}
                result = self.service.dispatch(operation, dict(query=query, **extra), principal=ACTOR)
                self.assertEqual(bool(result['results']), outcome == 'supported')
                for key in before:
                    self.assertEqual(self.count(key) - before[key], int(key == outcome), (operation, key))

    def test_original_validation_refusal_and_unknown_operation_survive(self):
        for operation in ('search', 'search_hybrid', 'search_page', 'embedding_search'):
            before = self.count('error')
            with self.assertRaises(ContractError):
                self.service.dispatch(operation, {'query': 'PRIVATE_QUERY', 'bogus': True}, principal=ACTOR)
            self.assertEqual(self.count('error'), before + 1)
        with self.assertRaises(ContractError) as caught:
            self.service.dispatch('does_not_exist', {})
        self.assertEqual(caught.exception.code, 'unknown_operation')
        with self.assertRaises(ContractPermissionError):
            self.service.dispatch('remember', {'content': 'x', 'source': 'test'})

    def test_retrieval_error_identity_and_one_trace(self):
        original = RuntimeError('PRIVATE_ORIGINAL_ERROR')
        trace = SimpleNamespace(enabled=True, record=lambda *a, **k: None)
        self.service.tracer = trace
        with patch.object(trace, 'record') as traced:
            with patch.object(self.service.store, 'search', side_effect=original):
                with self.assertRaises(RuntimeError) as caught:
                    self.service.dispatch('search_hybrid', {'query': 'PRIVATE_QUERY'}, principal=ACTOR)
        self.assertIs(caught.exception, original)
        self.assertEqual(self.count('error'), 1)
        traced.assert_called_once()
        self.assertIs(traced.call_args.kwargs['error'], original)

    def test_retrieval_telemetry_entry_and_exit_fail_open_without_retry(self):
        @contextmanager
        def enter_failure():
            raise RuntimeError('PRIVATE_METRICS_ENTER')
            yield

        @contextmanager
        def exit_failure():
            yield {'outcome': 'error'}
            raise RuntimeError('PRIVATE_METRICS_EXIT')

        for faulty in (enter_failure, exit_failure):
            with patch.object(self.metrics, 'retrieval', faulty):
                for operation in ('search', 'search_hybrid', 'search_page', 'embedding_search'):
                    with patch.object(self.service, '_dispatch_contract', wraps=self.service._dispatch_contract) as dispatch:
                        result = self.service.dispatch(operation, {'query': 'Cedar gateway'}, principal=ACTOR)
                    self.assertTrue(result['results'])
                    dispatch.assert_called_once()
                original = ValueError('PRIVATE_REFUSAL')
                with patch.object(self.service.store, 'search', side_effect=original):
                    with self.assertRaises(ValueError) as caught:
                        self.service.dispatch('search_hybrid', {'query': 'x'}, principal=ACTOR)
                self.assertIs(caught.exception, original)

    def test_trace_exceptions_never_replace_result_or_original_error(self):
        tracer = SimpleNamespace(enabled=True, record=lambda *a, **k: None)
        self.service.tracer = tracer
        with patch.object(tracer, 'record', side_effect=RuntimeError('PRIVATE_TRACE')) as traced:
            self.assertTrue(self.service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=ACTOR)['results'])
            self.assertEqual(traced.call_count, 1)
            original = ValueError('PRIVATE_REFUSAL')
            with patch.object(self.service.store, 'search', side_effect=original):
                with self.assertRaises(ValueError) as caught:
                    self.service.dispatch('search_hybrid', {'query': 'x'}, principal=ACTOR)
            self.assertIs(caught.exception, original)
            self.assertEqual(traced.call_count, 2)

    def test_remember_new_replay_conflict_and_no_key(self):
        before = self.lifecycle('remember')
        args = {'content': 'PRIVATE_NEW', 'source': 'synthetic', 'request_id': 'PRIVATE_REQUEST'}
        first = self.service.dispatch('remember', args, principal=ACTOR)
        self.assertEqual(self.service.dispatch('remember', args, principal=ACTOR), first)
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch('remember', dict(args, content='different'), principal=ACTOR)
        self.service.dispatch('remember', {'content': 'no key', 'source': 'synthetic'}, principal=ACTOR)
        after = self.lifecycle('remember')
        self.assertEqual({key: after[key] - before[key] for key in before},
                         {'ok': 3, 'error': 1, 'committed_new': 2, 'replayed': 1})
        self.assertEqual(value(self.metrics.snapshot(), 'lifecycle_mutations_total', operation='remember', outcome='ok'), after['committed_new'])

    def test_correct_replay_keeps_authorization_and_principal_binding(self):
        args = {'id': self.row['id'], 'content': 'PRIVATE_CORRECTION', 'source': 'synthetic', 'request_id': 'PRIVATE_CORRECTION_REQUEST'}
        first = self.service.dispatch('correct', args, principal=ACTOR)
        self.assertEqual(self.service.dispatch('correct', args, principal=ACTOR), first)
        with self.assertRaises(ValueError):
            self.service.dispatch('correct', args, principal=OTHER)
        self.assertEqual(self.lifecycle('correct'), {'ok': 2, 'error': 1, 'committed_new': 1, 'replayed': 1})

    def test_forget_new_replay_and_audit_failure(self):
        args = {'id': self.row['id'], 'request_id': 'PRIVATE_FORGET'}
        with patch.object(self.service.store, 'audit_event', side_effect=RuntimeError('PRIVATE_AUDIT')):
            with self.assertRaisesRegex(RuntimeError, 'PRIVATE_AUDIT'):
                self.service.dispatch('forget', args, principal=ACTOR)
        self.assertEqual(self.service.store.inspect(self.row['id'], principal=ACTOR)['status'], 'active')
        first = self.service.dispatch('forget', args, principal=ACTOR)
        self.assertEqual(self.service.dispatch('forget', args, principal=ACTOR), first)
        self.assertEqual(self.lifecycle('forget'), {'ok': 2, 'error': 1, 'committed_new': 1, 'replayed': 1})

    def test_retention_empty_plan_is_one_new_execution_not_one_purged_record(self):
        report = self.service.dispatch('retention_preview', {'now': '2026-01-02T00:00:00Z'}, principal=ACTOR)
        args = {key: report[key] for key in ('now', 'policy_version', 'preview_hash')}
        args.update(confirmed=True, request_id='PRIVATE_RETENTION')
        with patch.object(self.service.store, 'audit_event', side_effect=RuntimeError('PRIVATE_AUDIT')):
            with self.assertRaises(RuntimeError):
                self.service.dispatch('retention_execute', args, principal=ACTOR)
        first = self.service.dispatch('retention_execute', args, principal=ACTOR)
        self.assertEqual(self.service.dispatch('retention_execute', args, principal=ACTOR), first)
        self.assertEqual(first['counts']['local_payloads_purged'], 0)
        self.assertEqual(self.lifecycle('retention_execute'), {'ok': 2, 'error': 1, 'committed_new': 1, 'replayed': 1})

    def test_strict_audit_failure_rolls_back_no_committed_success(self):
        before = self.lifecycle('remember')
        with patch.object(self.service.store, 'audit_event', side_effect=RuntimeError('PRIVATE_AUDIT')):
            with self.assertRaisesRegex(RuntimeError, 'PRIVATE_AUDIT'):
                self.service.dispatch('remember', {'content': 'PRIVATE_ROLLBACK', 'source': 'synthetic', 'request_id': 'rollback'}, principal=ACTOR)
        with self.service.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM requests WHERE request_id='rollback'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM memories WHERE content='PRIVATE_ROLLBACK'").fetchone()[0], 0)
        after = self.lifecycle('remember')
        self.assertEqual(after['committed_new'], before['committed_new'])
        self.assertEqual(after['error'], before['error'] + 1)

    def test_caller_owned_rollback_cannot_be_reported_as_committed(self):
        before = self.lifecycle('remember')
        with self.assertRaisesRegex(RuntimeError, 'outer rollback'):
            with self.service.store.transaction():
                self.service.dispatch('remember', {'content': 'PRIVATE_OUTER_ROLLBACK', 'source': 'synthetic'}, principal=ACTOR)
                self.assertEqual(self.lifecycle('remember')['committed_new'], before['committed_new'])
                raise RuntimeError('outer rollback')
        self.assertEqual(self.lifecycle('remember')['committed_new'], before['committed_new'])

    def test_mutation_telemetry_failure_does_not_change_commit_or_refusal(self):
        with patch.object(self.metrics, 'mutation', side_effect=RuntimeError('PRIVATE_METRIC')):
            row = self.service.dispatch('remember', {'content': 'PRIVATE_COMMITTED', 'source': 'synthetic', 'request_id': 'committed'}, principal=ACTOR)
            self.assertEqual(self.service.store.inspect(row['id'], principal=ACTOR)['content'], 'PRIVATE_COMMITTED')
            with self.assertRaises(IdempotencyConflict):
                self.service.dispatch('remember', {'content': 'different', 'source': 'synthetic', 'request_id': 'committed'}, principal=ACTOR)
        with patch.object(self.metrics, 'lifecycle_attempt', side_effect=RuntimeError('PRIVATE_METRIC')):
            self.assertEqual(self.service.dispatch('remember', {'content': 'PRIVATE_COMMITTED', 'source': 'synthetic', 'request_id': 'committed'}, principal=ACTOR), row)
            with self.assertRaises(ContractPermissionError):
                self.service.dispatch('remember', {'content': 'x', 'source': 'synthetic'})

    def test_scope_verification_failure_disables_service_observation(self):
        before = self.metrics.snapshot()
        with patch.object(self.service.research, '_check_observability_scope', side_effect=ValueError('scope changed')):
            self.assertTrue(self.service.dispatch('search', {'query': 'Cedar gateway'}, principal=ACTOR)['results'])
        self.assertEqual(self.metrics.snapshot(), before)

    def test_metrics_do_not_retain_text_ids_requests_or_principals(self):
        self.service.dispatch('search_hybrid', {'query': 'PRIVATE_QUERY'}, principal=ACTOR)
        payload = json.dumps([self.metrics.snapshot(), self.metrics.lifecycle_snapshot()])
        for marker in ('PRIVATE_', self.row['id'], ACTOR.agent, ACTOR.workspace):
            self.assertNotIn(marker, payload)

    def test_nonretrieval_results_are_not_interpreted_as_retrieval_packets(self):
        sentinel = object()
        with patch.object(self.service, '_dispatch_contract', return_value=sentinel) as dispatch:
            self.assertIs(self.service.dispatch('health', {}), sentinel)
        dispatch.assert_called_once()

    def test_replay_ledger_failure_cannot_emit_new_commit(self):
        before = self.lifecycle('remember')
        with self.service.store._connection(write=True) as db:
            db.execute("CREATE TRIGGER reject_observability_request BEFORE INSERT ON requests BEGIN SELECT RAISE(ABORT,'PRIVATE_REPLAY_FAILURE'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'PRIVATE_REPLAY_FAILURE'):
            self.service.dispatch('remember', {'content': 'PRIVATE_REJECTED', 'source': 'synthetic', 'request_id': 'rejected'}, principal=ACTOR)
        with self.service.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories WHERE content='PRIVATE_REJECTED'").fetchone()[0], 0)
        self.assertEqual(self.lifecycle('remember')['committed_new'], before['committed_new'])

    def test_concurrent_remember_and_forget_retries_only_one_new_each(self):
        before = self.lifecycle('remember')
        def create(_):
            return self.service.dispatch('remember', {'content': 'PRIVATE_CONCURRENT', 'source': 'synthetic', 'request_id': 'concurrent'}, principal=ACTOR)
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(create, range(8)))
        self.assertEqual(len({row['id'] for row in rows}), 1)
        after = self.lifecycle('remember')
        self.assertEqual(after['ok'] - before['ok'], 8)
        self.assertEqual(after['committed_new'] - before['committed_new'], 1)
        self.assertEqual(after['replayed'] - before['replayed'], 7)
        def forget(_):
            return self.service.dispatch('forget', {'id': rows[0]['id'], 'request_id': 'concurrent-forget'}, principal=ACTOR)
        with ThreadPoolExecutor(max_workers=4) as pool:
            forgotten = list(pool.map(forget, range(8)))
        self.assertEqual(len({row['event_id'] for row in forgotten}), 1)
        self.assertEqual(self.lifecycle('forget'), {'ok': 8, 'error': 0, 'committed_new': 1, 'replayed': 7})

    def test_forget_telemetry_failure_preserves_committed_replay(self):
        args = {'id': self.row['id'], 'request_id': 'faulty-forget'}
        with patch.object(self.metrics, 'mutation', side_effect=RuntimeError('PRIVATE_METRIC')):
            first = self.service.dispatch('forget', args, principal=ACTOR)
            self.assertEqual(self.service.dispatch('forget', args, principal=ACTOR), first)
        self.assertEqual(self.service.store.inspect(self.row['id'], principal=ACTOR)['status'], 'deleted')

    def test_internal_lifecycle_copy_and_label_allowlist(self):
        first = self.metrics.lifecycle_snapshot()
        first['remember']['committed_new'] = 999
        self.assertNotEqual(self.lifecycle('remember')['committed_new'], 999)
        for args in [('PRIVATE_OPERATION', 'ok', None), ('forget', 'PRIVATE_OUTCOME', None),
                     ('forget', 'ok', 'PRIVATE_COMMIT'), ('forget', 'error', 'committed_new')]:
            with self.assertRaises(ValueError):
                self.metrics.lifecycle_attempt(*args)


if __name__ == '__main__':
    unittest.main()
