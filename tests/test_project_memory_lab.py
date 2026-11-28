"""Executable project-memory workflow must prove the real reviewed lifecycle."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

class ProjectMemoryLabTests(unittest.TestCase):
    def test_disposable_lab_reports_review_link_recall_and_invalidation(self):
        root = Path(__file__).resolve().parents[1]
        script = root / 'scripts/project_memory_lab.py'
        self.assertTrue(script.is_file(), 'missing executable project-memory workflow')
        env = {k: v for k, v in os.environ.items() if not k.startswith(('REMOTE_GPU_', 'PALIMPSEST_'))}
        env['PYTHONPATH'] = str(root)
        run = subprocess.run([sys.executable, str(script)], cwd=root, env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(run.stdout)
        self.assertTrue(report['synthetic_only'])
        self.assertEqual(report['facts_before_review'], 0)
        self.assertEqual(report['facts_after_review'], 1)
        self.assertTrue(report['unreviewed_approval_refused'])
        self.assertTrue(report['wrong_statement_refused'])
        self.assertTrue(report['review_replay_same_memory'])
        self.assertEqual(report['initial_link_status'], 'grounded')
        self.assertEqual(report['refreshed_link_status'], 'invalidated')
        self.assertTrue(report['fresh_session_recall'])
        self.assertTrue(report['foreign_workspace_empty'])
        self.assertTrue(report['after_forget_empty'])
        self.assertFalse(report['source_change_automatically_rewrites_memory'])
        self.assertEqual(report['network_used'], False)
        self.assertEqual(report['production_db_used'], False)
        self.assertNotIn('remember that', run.stdout.lower())
