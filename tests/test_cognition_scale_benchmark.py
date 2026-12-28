import io
import json
import unittest
from unittest.mock import patch

from scripts import benchmark_cognition_scale as benchmark


class CognitionScaleBenchmarkTests(unittest.TestCase):
    def test_million_does_not_schedule_exploratory_tier(self):
        def measure(size, seed):
            return dict(size=size, indexing_rate_records_per_second=1, memory_peak_bytes_python_tracemalloc=1)

        with (patch('sys.argv', ['bench', '--include-million', '--allow-large']),
              patch('sys.stdout', new_callable=io.StringIO) as output,
              patch.object(benchmark, 'run_tier', side_effect=measure) as runner,
              patch.object(benchmark.os, 'sysconf', return_value=2**20),
              patch.object(benchmark.shutil, 'disk_usage') as disk):
            disk.return_value.free = 51 * 1024**3
            benchmark.main()
            self.assertEqual([c.args[0] for c in runner.call_args_list], [*benchmark.TIERS, 1_000_000])
            self.assertEqual(disk.call_args.args[0], benchmark.tempfile.gettempdir())
            self.assertEqual(json.loads(output.getvalue().split('\n', 4)[4])['skipped_sizes'], ['10M'])

    def test_remote_million_refuses_without_budget_before_fixture(self):
        from scripts import benchmark_cognition_opensearch as remote
        with patch.object(remote, 'fixture', side_effect=AssertionError('premature allocation')):
            with self.assertRaisesRegex(ValueError, 'resource gate'):
                remote.run_tier(19300, 1_000_000, 'synthetic')

    def test_remote_checks_node_storage_before_writes(self):
        from scripts import benchmark_cognition_opensearch as remote
        with (patch.object(remote, 'headroom', return_value=(16 * 1024**3, 50 * 1024**3)),
              patch.object(remote, 'NativeOpenSearchVectorStore') as backend,
              patch.object(remote, 'fixture', side_effect=AssertionError('premature allocation'))):
            node = backend.return_value
            node.base_url = 'http://127.0.0.1:19300'
            node._request.side_effect = [
                {'name': 'disposable-scale64-node', 'cluster_name': 'palimpsest-authority-contract-test',
                 'version': {'distribution': 'opensearch', 'number': '3.9.0'}, 'cluster_uuid': 'synthetic'},
                {'nodes': {'local': {'fs': {'data': [{'available_in_bytes': 49 * 1024**3}]}}}},
            ]
            with self.assertRaisesRegex(ValueError, 'resource gate'):
                remote.run_tier(19300, 1_000_000, 'synthetic', allow_large=True)
            self.assertEqual([c.args for c in node._request.call_args_list],
                             [('GET', '/'), ('GET', '/_nodes/_local/stats/fs')])

    def test_large_tier_requires_explicit_budget_and_headroom(self):
        for allow, ram, disk in ((False, 32, 100), (True, 8, 100), (True, 32, 20)):
            with self.subTest(allow=allow, ram=ram, disk=disk):
                with self.assertRaisesRegex(ValueError, "resource gate"):
                    benchmark.check_resource_gate(1_000_000, available_bytes=ram * 1024**3,
                                                  free_disk_bytes=disk * 1024**3, allow_large=allow)

    def test_large_tier_passes_only_with_opt_in_and_headroom(self):
        self.assertIsNone(benchmark.check_resource_gate(1_000_000, available_bytes=16 * 1024**3,
                                                        free_disk_bytes=50 * 1024**3, allow_large=True))

    def test_fixture_is_deterministic_and_contains_all_controls(self):
        rows = benchmark.make_fixture(30, seed=7)
        self.assertEqual(rows, benchmark.make_fixture(30, seed=7))
        self.assertEqual(len(benchmark.digest_fixture(rows)), 64)
        self.assertTrue(any("cobalt-orbit-7391" in row[0] for row in rows))
        self.assertTrue(any("amber-archive-1824" in row[0] for row in rows))
        self.assertTrue(any(scope == "scope-b" for _, scope, _ in rows))

    def test_percentiles_and_quality_are_reported(self):
        result = benchmark.summarize([1.0, 2.0, 3.0, 4.0], [True, False])
        self.assertEqual(result["latency_ms"]["p50"], 2.5)
        self.assertEqual(result["latency_ms"]["p95"], 4.0)
        self.assertEqual(result["retrieval_quality"]["hit_rate"], 0.5)

    def test_native_tier_measures_selector_and_all_scope_controls(self):
        result = benchmark.run_tier(40, seed=11, repeats=1)
        self.assertEqual(result["controls"], {"beyond_prefix": "pass", "absent": "pass",
                                               "stale_revision": "pass", "superseding_revision": "pass",
                                               "cross_scope": "pass"})
        self.assertEqual(result["retrieval_quality"]["hit_rate"], 1.0)
        self.assertEqual(result["concurrency"], 1)
        self.assertGreater(result["disk_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
