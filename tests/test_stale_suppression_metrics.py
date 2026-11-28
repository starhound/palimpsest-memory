"""#48 candidate-bound suppression events on synthetic offline databases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import copy
import json
import threading
import unittest
from unittest.mock import patch

from evaluation.metrics_contract import validate_metrics
from evaluation.offline import ACTOR, OTHER, fixture_service, isolated_environment, remember
from palimpsest.observability import AggregateMetrics, stale_suppression_observer
from palimpsest.retrieval import support_decision
from tests.test_runtime_observability import value


class StaleSuppressionMetricsTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())
        self.metrics = self.service.research._metrics
        self.row = remember(self.service, 'PRIVATE_CONTENT Cedar gateway owner is Mira', visibility='private')

    def counts(self, metrics=None):
        return {row['labels']['reason']: row['value']
                for row in (metrics or self.metrics).snapshot()['series']
                if row['name'] == 'stale_suppressed_total'}

    def stale(self, service=None, row=None, unverifiable=False):
        service, row = service or self.service, row or self.row
        result = service.dispatch('stale_revalidate',
                                  dict(id=row['id'], **({'source_ref': 'evaluation:synthetic'} if unverifiable
                                                        else {'source_hash': 'changed-hash'})), principal=ACTOR)
        self.assertEqual(result['outcome'], 'unverifiable' if unverifiable else 'superseded')

    def test_recalled_then_revalidated_stale_same_query_suppresses_once_all_routes(self):
        for operation, extra in [('search', {}), ('search_hybrid', {}),
                                 ('search_hybrid', {'overlap_start': '2025-01-01T00:00:00Z'}),
                                 ('search_page', {}), ('embedding_search', {})]:
            with self.subTest(operation=operation, extra=extra), fixture_service() as service:
                row = remember(service, 'PRIVATE_CONTENT Cedar gateway owner is Mira', visibility='private')
                args = dict(query='Cedar gateway', **extra)
                self.assertTrue(service.dispatch(operation, args, principal=ACTOR)['results'])
                metrics = service.research._metrics
                before = self.counts(metrics)
                self.stale(service, row)
                self.assertEqual(self.counts(metrics), before)  # transitions are not suppressions
                self.assertFalse(service.dispatch(operation, args, principal=ACTOR)['results'])
                self.assertEqual(self.counts(metrics), dict(before, stale_superseded=before['stale_superseded'] + 1))
                after = self.counts(metrics)
                self.assertFalse(service.dispatch(operation, {'query': 'qqzzxxnomatch'}, principal=ACTOR)['results'])
                self.assertEqual(self.counts(metrics), after)

    def test_unverifiable_transition_and_repeated_requests(self):
        self.stale(unverifiable=True)
        for expected in (1, 2):
            self.assertFalse(self.service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=ACTOR)['results'])
            self.assertEqual(self.counts()['stale_unverifiable'], expected)

    def test_inventory_diagnostics_and_other_principal_do_not_count(self):
        self.stale()
        before = self.counts()
        self.service.store.lifecycle_summary()
        self.service.research.invalidate_forgotten()
        self.assertFalse(self.service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=OTHER)['results'])
        self.assertEqual(self.counts(), before)

    def test_direct_research_routes_are_wired_and_nested_calls_count_once(self):
        self.stale()
        for method in ('configured_hybrid_search', 'embedding_search'):
            before = self.counts()['stale_superseded']
            self.assertFalse(getattr(self.service.research, method)('Cedar gateway', principal=ACTOR))
            self.assertEqual(self.counts()['stale_superseded'], before + 1)

    def test_observer_detaches_on_success_and_original_exception(self):
        self.stale()
        self.service.dispatch('search', {'query': 'Cedar gateway'}, principal=ACTOR)
        before = self.counts()
        self.service.store.search('Cedar gateway', principal=ACTOR)
        self.assertEqual(self.counts(), before)
        original = RuntimeError('PRIVATE_OPERATION_ERROR')
        with patch.object(self.service.store, 'search', side_effect=original):
            with self.assertRaises(RuntimeError) as caught:
                self.service.dispatch('search', {'query': 'Cedar gateway'}, principal=ACTOR)
        self.assertIs(caught.exception, original)
        self.service.store.search('Cedar gateway', principal=ACTOR)
        self.assertEqual(self.counts(), before)

    def test_broken_sink_preserves_success_and_original_error(self):
        healthy = remember(self.service, 'Juniper gateway owner is Nora', visibility='private')
        self.stale()
        with patch.object(self.metrics, 'stale_suppressed', side_effect=RuntimeError('PRIVATE_TELEMETRY')) as sink:
            result = self.service.dispatch('search_hybrid', {'query': 'gateway'}, principal=ACTOR)
            self.assertEqual([r['id'] for r in result['results']], [healthy['id']])
            self.assertTrue(sink.called)
            original = ValueError('PRIVATE_ORIGINAL')
            real = self.service.store.search
            def failing(*args, **kwargs):
                real(*args, **kwargs)
                raise original
            with patch.object(self.service.store, 'search', side_effect=failing):
                with self.assertRaises(ValueError) as caught:
                    self.service.dispatch('search_hybrid', {'query': 'gateway'}, principal=ACTOR)
            self.assertIs(caught.exception, original)

    def test_concurrent_services_and_request_counts_do_not_cross(self):
        other = self.stack.enter_context(fixture_service())
        row = remember(other, 'PRIVATE_OTHER Cedar gateway owner is Nora', visibility='private')
        self.stale()
        self.stale(other, row, unverifiable=True)
        barrier = threading.Barrier(4)
        def run(index):
            service = self.service if index % 2 == 0 else other
            barrier.wait(timeout=10)
            for _ in range(4):
                self.assertFalse(service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=ACTOR)['results'])
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(run, range(4)))
        self.assertEqual(self.counts(), {'stale_or_inactive': 0, 'stale_superseded': 8, 'stale_unverifiable': 0})
        self.assertEqual(self.counts(other.research._metrics), {'stale_or_inactive': 0, 'stale_superseded': 0, 'stale_unverifiable': 8})

    def test_final_authoritative_recheck_observes_mid_request_stale_change(self):
        real = self.service.store.search
        def changed_after_recall(*args, **kwargs):
            rows = real(*args, **kwargs)
            self.assertTrue(rows)
            self.stale()
            return rows
        with patch.object(self.service.store, 'search', side_effect=changed_after_recall):
            self.assertFalse(self.service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=ACTOR)['results'])
        self.assertEqual(self.counts()['stale_superseded'], 1)

    def test_scope_verification_failure_disables_suppression(self):
        self.stale()
        before = self.counts()
        with patch.object(self.service.research, '_check_observability_scope', side_effect=ValueError('scope changed')):
            self.assertFalse(self.service.dispatch('search', {'query': 'Cedar gateway'}, principal=ACTOR)['results'])
        self.assertEqual(self.counts(), before)

    def test_snapshot_and_strict_wire_never_include_content_ids_or_queries(self):
        self.stale()
        self.service.dispatch('search_hybrid', {'query': 'PRIVATE_QUERY Cedar gateway'}, principal=ACTOR)
        payload = self.service.research.observability_snapshot(trusted_local=True)
        self.assertEqual(validate_metrics(payload), payload)
        for marker in ('PRIVATE_', self.row['id'], ACTOR.agent, ACTOR.workspace):
            self.assertNotIn(marker, json.dumps(payload))
        for change in ({'labels': {'reason': 'PRIVATE_QUERY'}}, {'labels': {'reason': 'stale_superseded', 'id': self.row['id']}},
                       {'value': True}, {'value': -1}, {'value': 1.5}):
            invalid = copy.deepcopy(payload)
            target = next(r for r in invalid['series'] if r['name'] == 'stale_suppressed_total')
            target.update(change)
            with self.assertRaises(ValueError):
                validate_metrics(invalid)


class SuppressionBoundaryTests(unittest.TestCase):
    def row(self, **extra):
        return dict(id='PRIVATE_ID', namespace='n', workspace='w', provenance_complete=True,
                    stale_status='superseded', status='active', **extra)

    def test_duplicate_reasons_are_atomic_and_count_once(self):
        metrics = AggregateMetrics()
        metrics.stale_suppressed(['stale_or_inactive', 'stale_or_inactive'])
        self.assertEqual(value(metrics.snapshot(), 'stale_suppressed_total', reason='stale_or_inactive'), 1)
        before = metrics.snapshot()
        with self.assertRaises(ValueError):
            metrics.stale_suppressed(['stale_superseded', 'PRIVATE_REASON'])
        self.assertEqual(metrics.snapshot(), before)

    def test_candidate_rechecks_deduplicate_only_within_one_request(self):
        metrics = AggregateMetrics()
        for expected in (1, 2):
            with stale_suppression_observer(metrics):
                for _ in range(3):
                    support_decision(self.row(), applicable_revision=True)
                with stale_suppression_observer(metrics):
                    support_decision(self.row(), applicable_revision=True)
            self.assertEqual(value(metrics.snapshot(), 'stale_suppressed_total', reason='stale_superseded'), expected)

    def test_non_candidate_support_validation_does_not_emit(self):
        metrics = AggregateMetrics()
        with stale_suppression_observer(metrics):
            support_decision(self.row())
        self.assertEqual(value(metrics.snapshot(), 'stale_suppressed_total', reason='stale_superseded'), 0)

    def test_nested_different_collectors_restore_outer_and_none_masks(self):
        outer, inner = AggregateMetrics(), AggregateMetrics()
        with stale_suppression_observer(outer):
            support_decision(self.row(), applicable_revision=True)
            with stale_suppression_observer(inner):
                support_decision(self.row(), applicable_revision=True)
            with stale_suppression_observer(None):
                support_decision(dict(self.row(), id='unobserved'), applicable_revision=True)
            support_decision(dict(self.row(), id='second'), applicable_revision=True)
        self.assertEqual(value(outer.snapshot(), 'stale_suppressed_total', reason='stale_superseded'), 2)
        self.assertEqual(value(inner.snapshot(), 'stale_suppressed_total', reason='stale_superseded'), 1)

    def test_scope_filters_rows_without_exporting_scope_labels(self):
        metrics = AggregateMetrics()
        with stale_suppression_observer(metrics, frozenset({('n', 'w')})):
            support_decision(dict(self.row(), workspace='elsewhere'), applicable_revision=True)
            support_decision(self.row(), applicable_revision=True)
        self.assertEqual(value(metrics.snapshot(), 'stale_suppressed_total', reason='stale_superseded'), 1)
        self.assertNotIn('elsewhere', json.dumps(metrics.snapshot()))

    def test_all_fixed_reasons_and_nonstale_rejections(self):
        metrics = AggregateMetrics()
        with stale_suppression_observer(metrics):
            support_decision(dict(self.row(), status='inactive', superseded_by='next'), applicable_revision=True)
            support_decision(dict(self.row(), id='unverifiable', stale_status='unverifiable'), applicable_revision=True)
            support_decision(dict(self.row(), id='low-support', stale_status='current', support_score=0), applicable_revision=True)
        for reason in ('stale_or_inactive', 'stale_superseded', 'stale_unverifiable'):
            self.assertEqual(value(metrics.snapshot(), 'stale_suppressed_total', reason=reason), 1)

    def test_async_contexts_isolate_observers_and_restore_outer(self):
        import asyncio
        first, second = AggregateMetrics(), AggregateMetrics()
        async def run(metrics):
            with stale_suppression_observer(metrics):
                await asyncio.sleep(0)
                support_decision(self.row(), applicable_revision=True)
                await asyncio.sleep(0)
        async def both():
            await asyncio.gather(run(first), run(second))
        asyncio.run(both())
        for metrics in (first, second):
            self.assertEqual(value(metrics.snapshot(), 'stale_suppressed_total', reason='stale_superseded'), 1)
        support_decision(self.row(), applicable_revision=True)
        self.assertEqual(value(second.snapshot(), 'stale_suppressed_total', reason='stale_superseded'), 1)


if __name__ == '__main__':
    unittest.main()
