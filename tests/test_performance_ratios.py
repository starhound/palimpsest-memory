"""Dedicated issue-47 runner timing and unchanged ratio-gate contracts."""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
import unittest
from unittest.mock import patch

from evaluation import load
from evaluation.load import MIXED_QUERIES, compare_baseline, run_load
from palimpsest.store import Store


class RatioTimingTests(unittest.TestCase):
    def test_raw_retrieval_clocks_and_sample_identity(self):
        report = run_load(sizes=(8,), requests=8, workers=2, profile='mixed-v2')
        self.assertTrue(report['passed'])
        for scenario in report['scenarios']:
            diagnostics = scenario['diagnostics']
            samples = diagnostics['retrievals']
            self.assertEqual([r['index'] for r in samples], list(range(8)))
            self.assertEqual([r['query'] for r in samples], list(MIXED_QUERIES) * 2)
            self.assertEqual(len(diagnostics['worker_setup']), 2)
            for row in samples:
                self.assertGreaterEqual(row['thread_cpu_ms'], 0)
                self.assertGreaterEqual(row['latency_ms'], 0)
                self.assertGreaterEqual(row['end_ms'], row['start_ms'])
            for group in scenario['workload']:
                values = [r['latency_ms'] for r in samples if r['query'] == group['query']]
                self.assertEqual(group['latency_ms']['p95'], max(values))
                self.assertEqual(group['latency_ms']['samples'], 2)

    def test_sleep_is_wall_time_not_thread_cpu(self):
        search = Store.search

        def delayed(store, query, **kwargs):
            time.sleep(.01)
            return search(store, query, **kwargs)

        with patch.object(Store, 'search', delayed):
            report = run_load(sizes=(4,), requests=4, workers=1, profile='mixed-v2')
        for scenario in report['scenarios']:
            negative = scenario['diagnostics']['retrievals'][-1]
            self.assertGreater(negative['latency_ms'] - negative['thread_cpu_ms'], 5)

    def test_negative_ratio_failure_cannot_be_overridden_by_diagnostics(self):
        report = run_load(sizes=(4,), requests=8, workers=1, profile='mixed-v2')
        changed = copy.deepcopy(report)
        group = changed['scenarios'][-1]['workload'][-1]
        group['latency_ms']['p95'] *= 2
        changed['scenarios'][-1]['diagnostics'] = {'claimed_noise': True}
        comparison = compare_baseline(changed, report)
        self.assertFalse(comparison['passed'])
        self.assertEqual(comparison['max_p95_ratio'], 1.5)
        self.assertFalse(comparison['rows'][-1]['workload'][-1]['passed'])

    def test_worker_warmup_never_overlaps_measured_retrieval(self):
        # A slow worker must not contaminate another worker's timed requests.
        # Instrument only the real deterministic public Store path.
        search = Store.search
        stores = set()
        lock = threading.Lock()

        def skewed(store, query, **kwargs):
            with lock:
                first = store not in stores
                stores.add(store)
                number = len(stores)
            if first:
                time.sleep(.08 if number % 2 else .005)
            return search(store, query, **kwargs)

        # Only run the deterministic mode: still the actual public runner/path,
        # and mixed-v2's four unmodified warmup and eight measured queries.
        with patch('evaluation.load.MODES', ('deterministic',)), \
                patch.object(Store, 'search', skewed):
            report = run_load(sizes=(8,), requests=8, workers=2, profile='mixed-v2')
        warm = report['scenarios'][-1]['diagnostics']
        self.assertLessEqual(max(r['end_ms'] for r in warm['worker_setup']),
                             min(r['start_ms'] for r in warm['retrievals']),
                             'excluded worker warmup overlapped timed retrieval')

    def test_healthy_workers_retain_concurrent_retrieval(self):
        search = Store.search
        paired = threading.Barrier(2)

        def concurrent_search(store, query, **kwargs):
            if threading.current_thread() is not threading.main_thread():
                paired.wait(timeout=2)
            return search(store, query, **kwargs)

        with patch('evaluation.load.MODES', ('deterministic',)), \
                patch.object(Store, 'search', concurrent_search):
            report = run_load(sizes=(4,), requests=4, workers=2)
        self.assertTrue(report['passed'])
        for scenario in report['scenarios']:
            self.assertEqual(scenario['peak_inflight'], 2)
            self.assertEqual(scenario['completed'], 4)
            self.assertEqual(len({row['worker'] for row in
                                  scenario['diagnostics']['retrievals']}), 2)

    def test_fewer_requests_than_workers_do_not_strand_setup_barrier(self):
        report = run_load(sizes=(4,), requests=1, workers=8)
        self.assertTrue(report['passed'])
        for scenario in report['scenarios']:
            self.assertEqual(len(scenario['diagnostics']['worker_setup']), 1)
            self.assertEqual(scenario['completed'], 1)

    def test_worker_setup_failure_is_reported_without_deadlock(self):
        with patch('evaluation.load.Service', side_effect=ValueError('private setup detail')):
            report = run_load(sizes=(4,), requests=4, workers=2, profile='mixed-v2')
        self.assertFalse(report['passed'])
        for scenario in report['scenarios']:
            self.assertEqual(scenario['completed'], 0)
            self.assertEqual(scenario['error_types'], ['ValueError'])
            self.assertIsNone(scenario['latency_ms']['p95'])
            self.assertEqual(scenario['diagnostics']['retrievals'], [])

    def test_unused_failed_worker_invalidates_entire_scenario(self):
        service = load.Service
        worker = threading.local()
        constructors = 0
        lock = threading.Lock()
        callback_timeouts = []

        def partial_setup(*args, **kwargs):
            nonlocal constructors
            with lock:
                constructors += 1
                worker.failed = constructors % 2 == 1
            if worker.failed:
                raise ValueError('PRIVATE_SETUP_SENTINEL')
            return service(*args, **kwargs)

        class SchedulerDelayPool(ThreadPoolExecutor):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.release_failed = threading.Event()

            def submit(self, fn, /, *args, **kwargs):
                if fn.__name__ != 'prepare_worker':
                    return super().submit(fn, *args, **kwargs)
                # Register before completion so the callback runs on the worker,
                # never on the submitting thread. The original setup is intact.
                registered = threading.Event()

                def gated_prepare():
                    if not registered.wait(5):
                        raise TimeoutError('preparation callback not registered')
                    return fn(*args, **kwargs)

                future = super().submit(gated_prepare)

                def deschedule(done):
                    if worker.failed and not self.release_failed.wait(5):
                        callback_timeouts.append(True)

                future.add_done_callback(deschedule)
                registered.set()
                return future

            def __exit__(self, *args):
                # Preparation futures are already complete. Hold only the failed
                # worker out of scheduling until all timed requests have drained.
                self.release_failed.set()
                return super().__exit__(*args)

        with patch('evaluation.load.MODES', ('deterministic',)), \
                patch('evaluation.load.Service', side_effect=partial_setup), \
                patch('evaluation.load.ThreadPoolExecutor', SchedulerDelayPool):
            report = run_load(sizes=(4,), requests=4, workers=2, profile='mixed-v2')
        self.assertEqual(callback_timeouts, [])
        self.assertEqual(constructors, 4)
        for scenario in report['scenarios']:
            setup = scenario['diagnostics']['worker_setup']
            self.assertEqual(sorted(str(row['error']) for row in setup),
                             ['None', 'ValueError'])
            failed = next(row['worker'] for row in setup if row['error'])
            # On the buggy runner all four real retrievals succeed on the healthy
            # worker; no successful observation is fabricated by this scheduler.
            self.assertTrue(all(row['worker'] != failed
                                for row in scenario['diagnostics']['retrievals']))
        self.assertFalse(report['passed'])
        self.assertNotIn('PRIVATE_SETUP_SENTINEL', json.dumps(report))
        for scenario in report['scenarios']:
            self.assertFalse(scenario['budget_passed'])
            self.assertEqual(scenario['completed'], 0)
            self.assertEqual(scenario['errors'], 4)
            self.assertEqual(scenario['error_types'], ['ValueError'])
            self.assertEqual(scenario['diagnostics']['retrievals'], [])
            self.assertEqual(scenario['latency_ms']['samples'], 0)
            self.assertIsNone(scenario['latency_ms']['p50'])
            self.assertIsNone(scenario['latency_ms']['p95'])
            for group in scenario['workload']:
                self.assertFalse(group['budget_passed'])
                self.assertEqual(group['completed'], 0)
                self.assertIsNone(group['latency_ms']['p95'])

    def test_broken_readiness_barrier_preserves_each_setup_exception(self):
        clock = [0.0]
        barriers = []
        constructors = 0
        lock = threading.Lock()

        class DeadlineBarrier(threading.Barrier):
            def __init__(self, parties):
                super().__init__(parties)
                self.timed_out = threading.Event()
                barriers.append(self)

            def wait(self, timeout=None):
                try:
                    return super().wait(timeout=timeout)
                except threading.BrokenBarrierError:
                    self.timed_out.set()
                    raise

        def failed_setup(*args, **kwargs):
            nonlocal constructors
            with lock:
                constructors += 1
                first = constructors % 2 == 1
            clock[0] = .999
            if first:
                raise ValueError('PRIVATE_FIRST_SETUP')
            # The real first wait exhausts its remaining .001-second budget.
            # Keep this coordination bounded even if barrier behavior regresses.
            if not barriers[-1].timed_out.wait(2):
                raise RuntimeError('barrier did not time out')
            raise TypeError('PRIVATE_SECOND_SETUP')

        with patch('evaluation.load.MODES', ('deterministic',)), \
                patch('evaluation.load.time.monotonic', side_effect=lambda: clock[0]), \
                patch('evaluation.load.threading.Barrier', DeadlineBarrier), \
                patch('evaluation.load.Service', side_effect=failed_setup):
            report = run_load(sizes=(4,), requests=4, workers=2,
                              profile='mixed-v2', max_seconds=1)
        self.assertFalse(report['passed'])
        self.assertEqual(constructors, 4)
        self.assertEqual(len(barriers), 2)
        self.assertTrue(all(barrier.timed_out.is_set() for barrier in barriers))
        for scenario in report['scenarios']:
            self.assertEqual(scenario['errors'], 4)
            self.assertEqual(scenario['completed'], 0)
            self.assertEqual(scenario['error_types'], ['TypeError', 'ValueError'])
            self.assertEqual(scenario['diagnostics']['retrievals'], [])
            setup = scenario['diagnostics']['worker_setup']
            self.assertEqual(sorted(row['error'] for row in setup), ['TypeError', 'ValueError'])
            self.assertTrue(all(row['readiness_error'] == 'DeadlineExceeded' for row in setup))
            self.assertTrue(all(row['end_ms'] >= row['start_ms'] for row in setup))
        self.assertNotIn('PRIVATE_FIRST_SETUP', json.dumps(report))
        self.assertNotIn('PRIVATE_SECOND_SETUP', json.dumps(report))

    def test_warmup_crossing_deadline_remains_failed(self):
        search = Store.search
        clock = [0.0]
        def expired(store, query, **kwargs):
            hits = search(store, query, **kwargs)
            clock[0] = 121.0
            return hits
        with patch('evaluation.load.time.monotonic', side_effect=lambda: clock[0]), \
                patch.object(Store, 'search', expired):
            report = run_load(sizes=(4,), requests=4, workers=2, profile='mixed-v2')
        self.assertFalse(report['passed'])
        for scenario in report['scenarios']:
            self.assertEqual(scenario['completed'], 0)
            self.assertEqual(scenario['error_types'], ['DeadlineExceeded'])

    def test_failed_retrieval_timing_is_retained_but_not_a_success_sample(self):
        search = Store.search

        def failed_negative(store, query, **kwargs):
            if query == MIXED_QUERIES[-1]:
                raise ValueError('private retrieval detail')
            return search(store, query, **kwargs)

        with patch.object(Store, 'search', failed_negative):
            report = run_load(sizes=(4,), requests=4, workers=1, profile='mixed-v2')
        cold = report['scenarios'][0]
        self.assertFalse(report['passed'])
        self.assertEqual(cold['completed'], 3)
        self.assertEqual(cold['errors'], 1)
        self.assertIsNone(cold['latency_ms']['p95'])
        self.assertEqual(len(cold['diagnostics']['retrievals']), 4)
        self.assertEqual(cold['workload'][-1]['completed'], 0)
        self.assertIsNone(cold['workload'][-1]['latency_ms']['p95'])


if __name__ == '__main__':
    unittest.main()
