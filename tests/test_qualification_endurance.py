"""Focused contracts for the bounded endurance runner."""
import tempfile
import unittest
from pathlib import Path

from palimpsest.store import Store
from scripts.qualify_authority_endurance import percentile, run


class EnduranceRunnerTests(unittest.TestCase):
    def test_wrong_uuid_does_not_initialize(self):
        from unittest.mock import patch

        from scripts import qualify_authority_endurance as runner

        with tempfile.TemporaryDirectory() as root, patch.object(runner.NativeOpenSearchVectorStore, '_request') as request:
            request.return_value = {'cluster_name': 'palimpsest-authority-contract-test', 'cluster_uuid': 'other',
                                    'version': {'number': '3.9.0', 'distribution': 'opensearch'}}
            with patch('sys.argv', ['run', '--authority', 'opensearch', '--data-dir', root + '/owned',
                                    '--opensearch-port', '19486', '--opensearch-cluster-name',
                                    'palimpsest-authority-contract-test', '--opensearch-cluster-uuid', 'expected']):
                with self.assertRaisesRegex(SystemExit, 'identity/version mismatch'):
                    runner.main()
            request.assert_called_once_with('GET', '/', root=True)

    def test_provider_failures_and_invalidation(self):
        from scripts import qualify_authority_endurance as runner
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / 'authority.sqlite3', namespace='synthetic', workspace='test')
            self.assertTrue(hasattr(runner, 'safety_probes'))
            proof = runner.safety_probes(store, Path(root))
            self.assertEqual(proof['slow'], 'unavailable')
            self.assertEqual(proof['partial_failure'], 'unavailable')
            self.assertTrue(proof['foreign_denied'])
            self.assertGreaterEqual(proof['correction_readback_ms'], 0)

    def test_percentile_uses_observed_sample(self):
        self.assertEqual(percentile([3.0, 1.0, 2.0, 4.0], .95), 4.0)

    def test_runner_rejects_non_finite_duration(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / 'authority.sqlite3', namespace='synthetic', workspace='test')
            with self.assertRaisesRegex(ValueError, 'finite'):
                run(store, seconds=float('nan'), workers=1)

    def test_native_authority_reports_storage_delta_and_zero_worker_fairness(self):
        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root)
            store = Store(data_dir / 'authority.sqlite3', namespace='synthetic', workspace='test')
            result = run(store, seconds=.15, workers=2, data_dir=data_dir)
        self.assertIsInstance(result['authoritative_storage_before_bytes'], int)
        self.assertIsInstance(result['authoritative_storage_after_bytes'], int)
        self.assertEqual(result['authoritative_storage_growth_bytes'],
                         result['authoritative_storage_after_bytes'] - result['authoritative_storage_before_bytes'])
        self.assertGreaterEqual(result['backlogged_worker_fairness_min_max_ratio'], 0.0)

    def test_native_authority_reports_confirmed_concurrent_pairs(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / 'authority.sqlite3', namespace='synthetic', workspace='test')
            result = run(store, seconds=.2, workers=2)
        self.assertGreater(result['completed_write_query_pairs'], 0, result['failures'])
        self.assertGreaterEqual(result['write_acknowledgments'], result['completed_write_query_pairs'])
        self.assertEqual(result['failure_count'], 0)
        self.assertGreater(result['throughput_pairs_per_second'], 0)
        self.assertIn('p95', result['latency_ms'])


if __name__ == '__main__':
    unittest.main()
