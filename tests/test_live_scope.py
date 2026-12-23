import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


class LiveScope(unittest.TestCase):
    def test_live_scope(self):
        workflow = Path(__file__).resolve().parents[1] / '.github/workflows/pull-request.yml'
        steps = yaml.safe_load(workflow.read_text())['jobs']['opensearch-authority-live']['steps']
        self.assertEqual(steps[0]['with']['fetch-depth'], 2)
        self.assertEqual(steps[1]['id'], 'live_scope')
        for step in steps[2:]:
            self.assertEqual(step.get('if'), "steps.live_scope.outputs.run_live != 'false'")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=root, text=True).strip()
            git('init', '-q')
            git('config', 'user.name', 'fixture')
            git('config', 'user.email', 'fixture@example.invalid')
            def commit(name):
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('fixture')
                git('add', '-A')
                git('commit', '-qm', 'fixture')
                return git('rev-parse', 'HEAD')
            def check(base, expected, event='pull_request'):
                output = root / '.git/output'
                output.write_text('')
                subprocess.run(['bash', '-ec', steps[1]['run']], cwd=root, check=True,
                               env=dict(os.environ, GITHUB_OUTPUT=str(output), GITHUB_EVENT_NAME=event,
                                        PR_BASE_SHA=base, GITHUB_SHA=git('rev-parse', 'HEAD')))
                self.assertEqual(output.read_text().strip(), 'run_live=' + expected)
            base = commit('palimpsest/store.py')
            docs = commit('docs/site/topic.md')
            check(base, 'false')
            check(base, 'true', 'workflow_dispatch')
            check('0' * 40, 'true')
            check(docs, 'true')
            commit('ui/src/Page.jsx')
            check(base, 'false')
            commit('tests/test_opensearch.py')
            check(base, 'true')
            original = git('rev-parse', 'HEAD')
            git('mv', 'palimpsest/store.py', 'docs/site/store.md')
            commit('README.md')
            check(original, 'true')
