"""Paired Hermes harness contracts. Fake runners exercise plumbing only."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from evaluation.hermes_benchmark import run_pair, score_pairs, validate_study


def study():
    return {'schema_version': 'paired-hermes-study-v1', 'study_id': 'synthetic-test',
            'model': 'fixture-model', 'provider': 'fixture-provider', 'timeout_seconds': 10,
            'tools': ['memory'], 'fixture_attestation': 'synthetic-disposable-only',
            'arms': {'baseline': {'endpoint': 'http://127.0.0.1:25301/mcp', 'database': 'baseline.sqlite3'},
                     'palimpsest': {'endpoint': 'http://127.0.0.1:25302/mcp', 'database': 'canary.sqlite3'}},
            'tasks': [{'id': 'owner', 'prompt': 'Who owns Cedar gateway?', 'kind': 'recall'},
                      {'id': 'stale', 'prompt': 'Who owns Cedar archive?', 'kind': 'stale_conflict'}]}


class PairedHermesBenchmarkTests(unittest.TestCase):
    def test_real_synthetic_fixture_preparation_never_starts_models_and_is_exclusive(self):
        from evaluation.hermes_fixture import prepare
        from palimpsest.store import Store
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'fresh-fixture'
            prepared = prepare(root, 'fixture-model', 'fixture-provider')
            validate_study(prepared)
            for arm, expected in (('baseline', 0), ('canary', 5)):
                store = Store(root / (arm + '.sqlite3'), namespace='paired-evaluation-v1',
                              workspace='paired-fixture', initialize=False, read_only=True)
                with store._connection() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], expected)
                hits = store.search('Cedar gateway owner')
                self.assertEqual(bool(hits), arm == 'canary')
                for query in ('Cedar archive owner', 'Cedar retention window', 'Cedar credential owner'):
                    self.assertEqual(store.search(query), [])
            with self.assertRaises(FileExistsError):
                prepare(root, 'fixture-model', 'fixture-provider')

    def test_study_rejects_mismatched_or_unsafe_controls(self):
        validate_study(study())
        for mutate in (lambda x: x.update(tools=['terminal']),
                       lambda x: x['arms']['baseline'].update(endpoint='http://127.0.0.1:15300/mcp'),
                       lambda x: x['arms']['baseline'].update(database='/production.sqlite3'),
                       lambda x: x['tasks'].append(copy.deepcopy(x['tasks'][0])),
                       lambda x: x.update(timeout_seconds=True),
                       lambda x: x.update(extra='unexpected')):
            value = study(); mutate(value)
            with self.assertRaises(ValueError):
                validate_study(value)

    def test_default_is_blocked_and_never_launches_a_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = run_pair(study(), root, '/missing/hermes', runner=lambda *a, **kw: self.fail('must not execute'))
        self.assertEqual(report['status'], 'blocked')
        self.assertEqual(report['completed'], 0)
        self.assertIsNone(report['task_scores'])
        self.assertIn('model calls not authorized', report['blockers'])

    def test_fake_runner_records_actual_usage_and_same_controls_without_raw_content(self):
        calls = []
        def runner(command, **kwargs):
            calls.append((command, kwargs))
            usage = Path(command[command.index('--usage-file') + 1])
            usage.write_text(json.dumps({'model': 'fixture-model', 'provider': 'fixture-provider',
                                         'input_tokens': 12, 'output_tokens': 4, 'total_tokens': 16,
                                         'api_calls': 1, 'completed': True, 'failed': False}))
            return subprocess.CompletedProcess(command, 0, 'PRIVATE ANSWER', '')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('baseline.sqlite3', 'canary.sqlite3'):
                (root / name).write_bytes(b'synthetic test bytes, not a real database')
            report = run_pair(study(), root, '/bin/true', authorize_model_calls=True, runner=runner)
            self.assertEqual(report['completed'], 4)
            self.assertEqual(len(calls), 4)
            self.assertEqual(report['status'], 'runtime-observed-unscored')
            self.assertTrue(all(r['input_tokens'] == 12 for r in report['observations']))
            self.assertTrue(all(r['context_delivery'] is None for r in report['observations']))
            for command, kwargs in calls:
                self.assertNotIn('--ignore-rules', command)  # would disable memory injection!
                self.assertIn('--model', command)
                self.assertIn('--provider', command)
                self.assertIn('memory', command)
                home = Path(kwargs['env']['HERMES_HOME'])
                self.assertTrue(home.is_relative_to(root))
                self.assertNotIn('REMOTE_GPU_EMBEDDING_URL', kwargs['env'])
                self.assertEqual(kwargs['env']['PALIMPSEST_EVAL_AGENT_IDENTITY'], 'custom')
            self.assertEqual(len({kw['env']['HERMES_HOME'] for _, kw in calls}), 4)
            self.assertNotIn('PRIVATE ANSWER', json.dumps(report))
            with self.assertRaises(FileExistsError):
                run_pair(study(), root, '/bin/true', authorize_model_calls=True, runner=runner)

    def test_usage_missing_mismatch_failure_or_timeout_never_scores_success(self):
        for mode in ('missing', 'mismatch', 'failure', 'timeout'):
            def runner(command, **kwargs):
                if mode == 'timeout':
                    raise subprocess.TimeoutExpired(command, kwargs['timeout'])
                if mode != 'missing':
                    Path(command[command.index('--usage-file') + 1]).write_text(json.dumps({
                        'model': 'wrong' if mode == 'mismatch' else 'fixture-model', 'provider': 'fixture-provider',
                        'input_tokens': 2, 'output_tokens': 1, 'total_tokens': 3, 'api_calls': 1,
                        'completed': mode != 'failure', 'failed': mode == 'failure'}))
                return subprocess.CompletedProcess(command, 0, 'secret', '')
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in ('baseline.sqlite3', 'canary.sqlite3'):
                    (root / name).write_bytes(b'fixture')
                report = run_pair(study(), root, '/bin/true', authorize_model_calls=True, runner=runner)
                self.assertEqual(report['completed'], 0)
                self.assertEqual(report['status'], 'incomplete')
                self.assertIsNone(report['task_scores'])

    def test_scores_require_hash_bound_independent_judgments_and_report_uncertainty(self):
        observations = []
        grades = []
        for index, case in enumerate(study()['tasks']):
            for arm in ('baseline', 'palimpsest'):
                observations.append({'task_id': case['id'], 'arm': arm, 'status': 'completed', 'output_sha256': 'a' * 64})
                grades.append({'task_id': case['id'], 'arm': arm, 'output_sha256': 'a' * 64,
                               'task_success': arm == 'palimpsest', 'unsupported_claims': index,
                               'stale_conflict_safe': None if index == 0 else True, 'source': 'synthetic reviewed rubric'})
        result = score_pairs(observations, grades)
        self.assertEqual(result['task_success']['paired_n'], 2)
        self.assertEqual(result['task_success']['mean_difference'], 1.0)
        self.assertLess(result['task_success']['ci95'][0], 1.0)
        self.assertEqual(result['stale_conflict_safe']['paired_n'], 1)
        self.assertIsNone(result['user_usefulness'])
        self.assertFalse(result['uplift_claim'])
        bad = copy.deepcopy(grades); bad[0]['output_sha256'] = 'b' * 64
        with self.assertRaises(ValueError):
            score_pairs(observations, bad)
        self.assertEqual(score_pairs(observations, grades[:-1])['task_success']['paired_n'], 1)
        with self.assertRaises(ValueError):
            score_pairs(observations, grades + [grades[0]])


if __name__ == '__main__':
    unittest.main()
