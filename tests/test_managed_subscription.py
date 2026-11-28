"""Focused contracts for managed-profile subscription observations, no inference."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from evaluation.managed_subscription import (MODEL, PROVIDER, evidence, prepare,
    summarize, validate_observation)
from evaluation.offline import isolated_environment


class ManagedSubscriptionTests(unittest.TestCase):
    def test_real_service_context_and_followup_packets_are_bounded(self):
        with tempfile.TemporaryDirectory() as directory, isolated_environment():
            root = Path(directory) / 'study'
            manifest = prepare(root)
            self.assertEqual(len(manifest['runs']), 16)
            for run in manifest['runs']:
                packet = evidence(root, run['run_id'], 'initial')
                self.assertNotIn('answer', json.dumps(packet))
                receipts = run['receipts']
                self.assertLessEqual(receipts[0]['byte_estimate'], 3000)
                self.assertEqual(receipts[-1]['followup_count'], receipts[1]['followup_count'])
                self.assertEqual(receipts[-1]['byte_estimate'], receipts[1]['byte_estimate'])
                if run['track'] == 'memory' and run['arm'] == 'baseline':
                    self.assertEqual(receipts[0]['included_count'], 0)
                if run['task_id'] == 'transition' and run['arm'] == 'palimpsest':
                    self.assertIn('VERIFYING', json.dumps(packet))
                if run['track'] == 'followup':
                    follow = evidence(root, run['run_id'], 'dependency')
                    self.assertEqual(follow['dependency'], 'carrier-policy')
                    self.assertEqual(receipts[0]['included_count'], 1)
                    self.assertEqual(receipts[1]['included_count'], 2 if run['arm'] == 'palimpsest' else 1)
                    self.assertEqual('CARRIERS_ONLY' in json.dumps(follow), False)
            with self.assertRaises(ValueError):
                evidence(root, '../secret', 'initial')
            with self.assertRaises(ValueError):
                evidence(root, 'r00', 'dependency')

    def observation(self):
        return {'run_id': 'r00', 'status': 'completed', 'session_id': 'real-session-receipt',
            'model': MODEL, 'billing_provider': PROVIDER, 'billing_mode': 'subscription_included',
            'final_text': '{"decision":"VERIFYING"}', 'input_tokens': 20, 'output_tokens': 5,
            'total_tokens': 25, 'api_calls': 2, 'latency_ms': 100,
            'tool_names': ['terminal'], 'tool_schema_sha256': 'a' * 64,
            'tool_results': 1, 'commands': ['approved'], 'error': None}

    def test_route_and_actual_tool_calls_fail_closed(self):
        run = {'run_id': 'r00', 'commands': ['approved']}
        self.assertTrue(validate_observation(self.observation(), run))
        for field, value in [('billing_provider', 'openai'), ('model', 'fallback'),
                             ('billing_mode', 'metered'), ('tool_schema_sha256', 'z' * 64),
                             ('commands', ['other']), ('tool_results', 0),
                             ('total_tokens', 2), ('api_calls', True),
                             ('session_id', ''), ('tool_schema_sha256', '')]:
            with self.subTest(field=field):
                row = self.observation(); row[field] = value
                with self.assertRaises(ValueError):
                    validate_observation(row, run)

    def test_failures_are_not_scored_and_missing_pairs_are_rejected(self):
        run = {'run_id': 'r00', 'task_id': 'transition', 'kind': 'task',
            'track': 'memory', 'arm': 'baseline', 'commands': ['approved'],
            'receipts': [], 'context_bytes': {}}
        manifest = {'model': MODEL, 'runs': [run]}
        row = self.observation(); row['status'] = 'failed'; row['error'] = 'HTTP 401'
        result = summarize(manifest, [row])
        self.assertEqual(result['completed'], 0)
        self.assertEqual(result['automated_scores']['memory']['task_success']['paired_n'], 0)
        self.assertIsNone(result['automated_scores']['memory']['task_success']['mean_difference'])
        self.assertIsNone(result['human_judgments'])
        self.assertFalse(result['uplift_claim'])
        with self.assertRaises(ValueError):
            summarize(manifest, [])
        with self.assertRaises(ValueError):
            summarize(manifest, [row, copy.deepcopy(row)])


if __name__ == '__main__':
    unittest.main()
