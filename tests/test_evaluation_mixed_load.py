"""Bounded mixed scale workload accounting; no providers or production stores."""
import copy
from contextlib import redirect_stdout
import io
import json
import math
import unittest
from unittest.mock import patch

from evaluation.load import MIXED_QUERIES, _mixed_content, compare_baseline, main, run_load
from palimpsest.store import Store


class MixedLoadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_load(sizes=(12,), requests=8, workers=2, profile='mixed-v2', row_bytes=1024)

    def test_real_mixed_workload_counts_modes_context_and_cache(self):
        report = self.report
        self.assertTrue(report['passed'])
        self.assertIsNone(report['real_task_latency_ms'])
        self.assertEqual(len(report['scenarios']), 6)
        self.assertEqual(report['fixtures'][0]['total_content_bytes'],
                         sum(len(_mixed_content(i, 1024).encode()) for i in range(12)))
        self.assertGreater(report['fixtures'][0]['sqlite_bytes'], 0)
        for row in report['scenarios']:
            self.assertEqual(row['completed'], 8)
            self.assertEqual(row['errors'], 0)
            self.assertLessEqual(row['peak_inflight'], 2)
            self.assertEqual([group['query'] for group in row['workload']], list(MIXED_QUERIES))
            for group in row['workload']:
                self.assertEqual(group['requested'], 2)
                self.assertEqual(group['completed'], 2)
                self.assertTrue(group['budget_passed'])
                self.assertEqual(group['latency_ms']['samples'], 2)
                if group['expected'] == 'empty':
                    self.assertEqual(group['context_bytes']['p95'], 0)
                else:
                    self.assertGreater(group['context_bytes']['p50'], 0)
            if row['mode'] == 'provider-outage':
                self.assertEqual(row['fallback_count'], 6)
            if row['mode'] == 'vector-fixture':
                self.assertEqual(row['query_cache_hits'], 6 if row['cache'] == 'warm' else 0)

    def test_exact_row_byte_bounds_and_deterministic_content(self):
        for maximum in (128, 1024, 8192):
            rows = [_mixed_content(i, maximum) for i in range(20)]
            self.assertEqual(rows, [_mixed_content(i, maximum) for i in range(20)])
            self.assertTrue(all(128 <= len(row.encode()) <= maximum for row in rows))
            self.assertTrue(all('quantum banana telescope' not in row for row in rows))

    def test_validation_precedes_any_fixture_writes(self):
        for kwargs in ({'profile': 'unknown'}, {'row_bytes': True}, {'row_bytes': 127},
                       {'row_bytes': 8193}, {'sizes': (3,)}, {'requests': 3},
                       {'sizes': (3000,), 'row_bytes': 8192}):
            params = dict(sizes=(12,), requests=8, workers=2, profile='mixed-v2')
            params.update(kwargs)
            with self.subTest(kwargs=kwargs), patch('evaluation.load.fixture_service') as fixture:
                with self.assertRaises(ValueError):
                    run_load(**params)
                fixture.assert_not_called()

    def test_per_query_regression_cannot_hide_in_aggregate(self):
        report = self.report
        self.assertTrue(compare_baseline(report, report)['passed'])
        changed = copy.deepcopy(report)
        changed['scenarios'][0]['workload'][0]['latency_ms']['p95'] *= 3
        comparison = compare_baseline(changed, report)
        self.assertFalse(comparison['passed'])
        self.assertEqual(comparison['rows'][0]['p95_ratio'], 1.0)
        self.assertFalse(comparison['rows'][0]['workload'][0]['passed'])
        missing = copy.deepcopy(report)
        del missing['scenarios'][0]['workload']
        with self.assertRaisesRegex(ValueError, 'workload mismatch'):
            compare_baseline(missing, report)
        changed = copy.deepcopy(report)
        changed['configuration']['row_bytes_max'] *= 2
        with self.assertRaisesRegex(ValueError, 'configuration/corpus mismatch'):
            compare_baseline(changed, report)

    def test_wrong_negative_results_fail_not_fast_abstention_success(self):
        search = Store.search

        def leaking(store, query, **kwargs):
            return search(store, MIXED_QUERIES[0] if query == MIXED_QUERIES[-1] else query, **kwargs)

        with patch.object(Store, 'search', leaking):
            report = run_load(sizes=(4,), requests=4, workers=1, profile='mixed-v2')
        self.assertFalse(report['passed'])
        for row in report['scenarios']:
            self.assertIn('NegativeControlFailed', row['error_types'])
            self.assertIsNone(row['latency_ms']['p95'])
            self.assertEqual(row['workload'][-1]['completed'], 0)
            self.assertIsNone(row['workload'][-1]['latency_ms']['p95'])

    def test_missing_scenarios_in_both_reports_are_not_a_matched_baseline(self):
        report = copy.deepcopy(self.report)
        report['scenarios'].pop()
        with self.assertRaisesRegex(ValueError, 'scenarios mismatch'):
            compare_baseline(report, report)

    def test_incomplete_or_invalid_measurements_cannot_pass_comparison(self):
        for mutation in ('scenario_count', 'group_count', 'samples', 'negative', 'nan', 'infinity'):
            report = copy.deepcopy(self.report)
            row = report['scenarios'][0]
            with self.subTest(mutation=mutation):
                if mutation == 'scenario_count':
                    row['completed'] -= 1
                elif mutation == 'group_count':
                    row['workload'][0]['requested'] = row['workload'][0]['completed'] = 1
                elif mutation == 'samples':
                    row['workload'][0]['latency_ms']['samples'] = 0
                else:
                    row['workload'][0]['latency_ms']['p95'] = {
                        'negative': -1, 'nan': math.nan, 'infinity': math.inf}[mutation]
                self.assertFalse(compare_baseline(report, report)['passed'])

    def test_partial_positive_results_do_not_pass_topic_control(self):
        search = Store.search

        def partial(store, query, **kwargs):
            return search(store, query, **kwargs)[:1]

        with patch.object(Store, 'search', partial):
            report = run_load(sizes=(8,), requests=4, workers=1, profile='mixed-v2')
        self.assertFalse(report['passed'])
        self.assertIn('IncompletePositiveControl', report['scenarios'][0]['error_types'])

    def test_request_crossing_deadline_is_not_reported_successful(self):
        search = Store.search
        clock = [0.0]

        def over_budget(store, query, **kwargs):
            rows = search(store, query, **kwargs)
            clock[0] = 121.0
            return rows

        with patch('evaluation.load.time.monotonic', side_effect=lambda: clock[0]), \
                patch.object(Store, 'search', over_budget):
            report = run_load(sizes=(4,), requests=4, workers=1, profile='mixed-v2')
        self.assertFalse(report['passed'])
        self.assertEqual(report['scenarios'][0]['completed'], 0)
        self.assertEqual(report['scenarios'][0]['errors'], 4)
        self.assertEqual(report['scenarios'][0]['error_types'], ['DeadlineExceeded'])

    def test_empty_positive_controls_are_not_accepted(self):
        with patch.object(Store, 'search', return_value=[]):
            report = run_load(sizes=(4,), requests=4, workers=1, profile='mixed-v2')
        self.assertFalse(report['passed'])
        for row in report['scenarios']:
            self.assertIn('EmptyPositiveControl', row['error_types'])
            self.assertEqual(row['completed'], 1)
            self.assertFalse(row['budget_passed'])
            self.assertIsNone(row['latency_ms']['p95'])

    def test_cli_distinguishes_budget_failure_from_execution_failure(self):
        for passed, expected_exit in ((True, 0), (False, 1)):
            output = io.StringIO()
            with self.subTest(passed=passed), redirect_stdout(output), \
                    patch('evaluation.load.run_load', return_value={'passed': passed}) as runner:
                self.assertEqual(main(['--profile', 'mixed-v2', '--row-bytes', '2048']), expected_exit)
            self.assertEqual(json.loads(output.getvalue()), {'passed': passed})
            self.assertEqual(runner.call_args.kwargs, {'profile': 'mixed-v2', 'row_bytes': 2048})
        output = io.StringIO()
        with redirect_stdout(output), patch('evaluation.load.run_load', side_effect=TimeoutError('SECRET')):
            self.assertEqual(main([]), 2)
        self.assertEqual(json.loads(output.getvalue()), {'passed': False, 'error': 'bounded load failed'})
        self.assertNotIn('SECRET', output.getvalue())


if __name__ == '__main__':
    unittest.main()
