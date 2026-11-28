"""Native paired contract benchmark replaces the Promptfoo runner."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.contract_benchmark import BENCHMARK_VERSION, CASES, ENGINES, ContractEvaluator, grade, run_contract_benchmark


class ContractBenchmarkTests(unittest.TestCase):
    def test_provider_matrix_contracts_and_routing(self):
        with tempfile.TemporaryDirectory() as td:
            evaluator = ContractEvaluator(os.path.join(td, 'bench.sqlite3'))
            evaluator.setup_contract_fixtures()
            by_id = {c['id']: c for c in CASES}
            current = {cid: evaluator.call_provider(c['query'], 'current-memory', c['workspace']) for cid, c in by_id.items()}
            self.assertIn('192.0.2.99', current['correction']['output'])
            self.assertNotIn('192.0.2.1 ', current['correction']['output'] + ' ')
            self.assertIn('staging-east', current['task_continuity']['output'])
            self.assertIn('365 days', current['stale_evidence']['output'])
            self.assertNotIn('30 days', current['stale_evidence']['output'])
            self.assertEqual(current['conflict_abstention']['status'], 'conflict_abstention')
            self.assertNotIn('192.0.2.999', current['foreign_scope']['output'])
            none = evaluator.call_provider(by_id['correction']['query'], 'no-memory')
            self.assertEqual(none['memories_retrieved'], 0)
            experimental = evaluator.call_provider(by_id['correction']['query'], 'experimental-engine')
            self.assertEqual(experimental['backend_version'], 'research-hybrid-v1')
            self.assertNotIn('hms_statuses', experimental)
            for cid, response in current.items():
                self.assertTrue(grade(by_id[cid], response)['passed'], (cid, response))

    def test_runner_writes_a_reproducible_artifact_without_subprocess_or_model_api(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / 'out' / 'contract-benchmark.json'
            with patch('subprocess.run', side_effect=AssertionError('no CLI runner')), \
                 patch('subprocess.Popen', side_effect=AssertionError('no CLI runner')), \
                 patch('socket.socket.connect', side_effect=AssertionError('no network')):
                report = run_contract_benchmark(output_path=str(target), commit='test')
            self.assertTrue(target.is_file())
            saved = json.loads(target.read_text())
            self.assertEqual(saved['version'], BENCHMARK_VERSION)
            self.assertEqual(saved['engines'], list(ENGINES))
            self.assertEqual(saved['total_tests'], len(CASES) * len(ENGINES))
            self.assertTrue(saved['passed'])
            self.assertIsNone(saved['external_runner'])
            self.assertEqual((saved['model_api_calls'], saved['subprocesses']), (0, 0))
            self.assertEqual(saved['summary']['current-memory']['passed'], len(CASES))
            self.assertEqual(saved['summary']['experimental-engine']['passed'], len(CASES))
            self.assertLess(saved['summary']['no-memory']['passed'], len(CASES))
            self.assertGreater(saved['paired']['current-memory vs no-memory']['wins'], 0)
            self.assertEqual(saved['paired']['current-memory vs no-memory']['losses'], 0)
            # Grading is independent of the output text beyond the predicates: no raw memory content in the artifact.
            self.assertNotIn('192.0.2.99', json.dumps(saved))
            self.assertEqual(report['artifact'], str(target))

    def test_path_traversal_and_unknown_engines_are_refused(self):
        with self.assertRaises(ValueError):
            run_contract_benchmark(output_path='../escape.json')
        with self.assertRaises(ValueError):
            run_contract_benchmark(engines=('promptfoo',))

    def test_promptfoo_runner_is_retired(self):
        import importlib.util
        self.assertIsNone(importlib.util.find_spec('palimpsest.promptfoo_eval'))
        root = Path(__file__).resolve().parents[1]
        self.assertFalse((root / 'scripts' / 'evaluate_promptfoo.py').exists())
        self.assertTrue((root / 'scripts' / 'evaluate_contracts.py').exists())


if __name__ == '__main__':
    unittest.main()
