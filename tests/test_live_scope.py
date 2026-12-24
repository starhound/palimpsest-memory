import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


class LiveScope(unittest.TestCase):
    def test_live_scope(self):
        self.check_scope('pull-request.yml', 'opensearch-authority-live', 'live', 'false')

    def test_browser_scope(self):
        self.check_scope('local-ui.yml', 'browser', 'browser', 'true')

    def check_scope(self, filename, job, scope, ui_expected):
        workflow = Path(__file__).resolve().parents[1] / '.github/workflows' / filename
        steps = yaml.safe_load(workflow.read_text())['jobs'][job]['steps']
        self.assertEqual(steps[0]['with']['fetch-depth'], 2)
        self.assertEqual(steps[1]['id'], f'{scope}_scope')
        for step in steps[2:]:
            guard = f"steps.{scope}_scope.outputs.run_{scope} != 'false'"
            if step.get('run') == 'npm test':
                guard += " && github.event_name != 'pull_request'"
            elif step.get('run') == 'python3 ../scripts/pr_ui_tests.py':
                guard += " && github.event_name == 'pull_request'"
            self.assertEqual(step.get('if'), guard)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'scripts').mkdir()
            (root / 'scripts/pr_lanes.py').write_bytes((workflow.parents[2] / 'scripts/pr_lanes.py').read_bytes())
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
                subprocess.run(['bash', '-ec', steps[1]['run']], cwd=root, check=True, capture_output=True,
                               env=dict(os.environ, GITHUB_OUTPUT=str(output), GITHUB_EVENT_NAME=event,
                                        PR_BASE_SHA=base, GITHUB_SHA=git('rev-parse', 'HEAD')))
                self.assertEqual(output.read_text().strip(), f'run_{scope}=' + expected)
            base = commit('palimpsest/store.py')
            docs = commit('docs/site/topic.md')
            check(base, 'false')
            check(base, 'true', 'workflow_dispatch')
            check('0' * 40, 'true')
            check(docs, 'true')
            commit('ui/src/Page.jsx')
            check(base, ui_expected)
            commit('palimpsest/domains/operations/service.py')
            check(base, 'true')
            original = git('rev-parse', 'HEAD')
            git('mv', 'palimpsest/store.py', 'docs/site/store.md')
            commit('README.md')
            check(original, 'true')
