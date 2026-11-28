"""Local verification of the tag-only adversarial release step, never a release run."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import unittest
from unittest.mock import patch

from evaluation.adversarial import main

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflows/release-gates.yml'
STEP = ('      - name: Run versioned adversarial-v1 gate\n'
        '        run: env -u REMOTE_GPU_EMBEDDING_URL PYTHONPATH=. .venv-release/bin/python '
        '-m evaluation.adversarial --corpus evaluation/adversarial_v1.json > adversarial-v1.json\n')


class EvaluationReleaseGateTests(unittest.TestCase):
    def test_release_trigger_stays_tag_only_and_gate_is_required_before_build(self):
        workflow = WORKFLOW.read_text()
        self.assertEqual(workflow.split('permissions:', 1)[0],
                         "name: Tagged release gates\n\non:\n  push:\n    tags:\n      - 'v*'\n\n")
        self.assertEqual(workflow.count(STEP), 1)
        self.assertLess(workflow.index(STEP), workflow.index('      - name: Build the release image'))
        # The gate's entire step is fixed: no conditional or continue-on-error.
        self.assertEqual(workflow.split(STEP, 1)[1].splitlines()[0], '')

    def test_exact_gate_command_with_existing_interpreter_runs_offline(self):
        self.assertIn(STEP, WORKFLOW.read_text())
        command = shlex.split(STEP.split('        run: ', 1)[1])
        self.assertEqual(command[-2:], ['>', 'adversarial-v1.json'])
        command = command[:-2]
        command[command.index('.venv-release/bin/python')] = sys.executable
        env = dict(os.environ, REMOTE_GPU_EMBEDDING_URL='http://127.0.0.1:1')
        result = subprocess.run(command, cwd=ROOT, env=env, text=True,
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report['passed'])
        self.assertEqual(report['errors'], 0)
        self.assertEqual(report['dataset_version'], 'adversarial-v1')
        self.assertEqual(report['dataset_sha256'], hashlib.sha256(
            (ROOT / 'evaluation/adversarial_v1.json').read_bytes()).hexdigest())
        self.assertEqual(len(report['rows']), 55)
        self.assertTrue(any(not row['expected_abstention'] for row in report['rows']))

    def test_cli_regression_error_and_invalid_corpus_are_nonzero(self):
        for report, expected in [({'passed': False, 'errors': 0}, 1),
                                 ({'passed': False, 'errors': 1}, 2),
                                 ({'passed': True, 'errors': 0}, 0)]:
            with self.subTest(report=report), patch('evaluation.adversarial.run', return_value=report):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(main([]), expected)
        with patch('evaluation.adversarial.run', side_effect=ValueError('invalid corpus')):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([]), 2)


if __name__ == '__main__':
    unittest.main()
