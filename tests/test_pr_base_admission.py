"""Exercise the actual workflow shell against disposable real Git remotes."""
import base64
import os
import subprocess
import tempfile
import threading
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class PRBaseAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.remote = self.path / 'origin.git'
        self.repo = self.path / 'repo'
        self.git('init', '--bare', str(self.remote), cwd=self.path)
        self.git('init', str(self.repo), cwd=self.path)
        self.git('config', 'user.name', 'CI Fixture')
        self.git('config', 'user.email', 'ci@example.invalid')
        self.git('checkout', '-b', 'master')
        self.commit('base')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('remote', 'add', 'origin', str(self.remote))
        self.git('push', 'origin', 'master')
        self.git('checkout', '-b', 'candidate')
        self.commit('candidate')
        self.head = self.git('rev-parse', 'HEAD')
        self.git('checkout', 'master')
        self.git('merge', '--no-ff', 'candidate', '-m', 'Test integration')
        self.merge = self.git('rev-parse', 'HEAD')
        self.env = dict(os.environ, PR_BASE_REF='master', PR_BASE_SHA=self.base,
                        PR_HEAD_SHA=self.head, PR_READ_TOKEN='synthetic-ci-read-token',
                        GIT_TERMINAL_PROMPT='0')

    def git(self, *args, cwd=None):
        result = subprocess.run(['git', *args], cwd=cwd or self.repo,
                                text=True, capture_output=True, timeout=10,
                                check=True)
        return result.stdout.strip()

    def commit(self, name):
        (self.repo / name).write_text(name)
        self.git('add', name)
        self.git('commit', '-m', name)

    def gate(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/pull-request.yml').read_text())
        steps = workflow['jobs']['core']['steps']
        gates = [s for s in steps if s.get('name') == 'Reject an advanced PR base']
        self.assertEqual(len(gates), 1, 'required full-suite job has no final base-admission gate')
        self.assertEqual(steps[-1], gates[0], 'base admission must follow every core gate')
        self.assertEqual(gates[0]['if'], "github.event_name == 'pull_request'")
        return subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', gates[0]['run']],
                              cwd=self.repo, env=self.env, text=True,
                              capture_output=True, timeout=25)

    def authenticated_origin(self):
        self.git('update-server-info', cwd=self.remote)
        expected = 'Basic ' + base64.b64encode(
            b'x-access-token:synthetic-ci-read-token').decode('ascii')
        observed = []

        class Handler(SimpleHTTPRequestHandler):
            def do_GET(handler):
                authorized = handler.headers.get('Authorization') == expected
                observed.append(authorized)
                if not authorized:
                    handler.send_response(401)
                    handler.end_headers()
                    return
                super().do_GET()

            def log_message(handler, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0),
                                     partial(Handler, directory=str(self.path)))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

        self.addCleanup(close)
        url = f'http://127.0.0.1:{server.server_port}/origin.git'
        self.git('remote', 'set-url', 'origin', url)
        return observed

    def test_private_remote_uses_ephemeral_authentication(self):
        observed = self.authenticated_origin()
        config = self.repo / '.git/config'
        before = config.read_bytes()
        result = self.gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'pr_base_current')
        self.assertTrue(observed)
        self.assertTrue(all(observed))
        self.assertEqual(config.read_bytes(), before)
        self.assertNotIn(self.env['PR_READ_TOKEN'], result.stdout + result.stderr)

    def test_wrong_token_refuses_private_remote_without_disclosure(self):
        observed = self.authenticated_origin()
        self.env['PR_READ_TOKEN'] = 'synthetic-wrong-token'
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), 'pr_base_unavailable')
        self.assertTrue(observed)
        self.assertFalse(any(observed))
        self.assertNotIn('synthetic-wrong-token', result.stdout + result.stderr)

    def test_missing_token_refuses_private_remote_without_prompt(self):
        observed = self.authenticated_origin()
        self.env.pop('PR_READ_TOKEN')
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), 'pr_base_unavailable')
        self.assertTrue(observed)
        self.assertFalse(any(observed))

    def test_actions_token_is_step_scoped_without_persisted_credentials(self):
        workflow = yaml.safe_load((ROOT / '.github/workflows/pull-request.yml').read_text())
        self.assertEqual(workflow['permissions'], {'contents': 'read'})
        self.assertNotIn('PR_READ_TOKEN', workflow.get('env', {}))
        for job in workflow['jobs'].values():
            self.assertNotIn('PR_READ_TOKEN', job.get('env', {}))
            for step in job['steps']:
                if step.get('name') == 'Reject an advanced PR base':
                    self.assertEqual(step['env']['PR_READ_TOKEN'], '${{ github.token }}')
                else:
                    self.assertNotIn('PR_READ_TOKEN', step.get('env', {}))
                if step.get('uses', '').startswith('actions/checkout@'):
                    self.assertIs(step['with']['persist-credentials'], False)

    def test_advanced_base_is_refused_by_actual_workflow(self):
        self.git('checkout', '--detach', self.base)
        self.commit('concurrent-base')
        self.git('push', 'origin', 'HEAD:master')
        self.git('checkout', '--detach', self.merge)
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('pr_base_advanced', result.stdout)
        self.assertNotIn(self.base, result.stdout)

    def test_unchanged_base_accepts_exact_merge_checkout(self):
        result = self.gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), 'pr_base_current')

    def test_head_checkout_cannot_impersonate_tested_merge(self):
        self.git('checkout', '--detach', self.head)
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('pr_checkout_mismatch', result.stdout)

    def test_wildcard_ref_cannot_match_the_authorized_base(self):
        self.env['PR_BASE_REF'] = 'mast*'
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('pr_base_ref_invalid', result.stdout)

    def test_missing_remote_ref_is_refused(self):
        self.env['PR_BASE_REF'] = 'missing'
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), 'pr_base_unavailable')

    def test_other_head_cannot_borrow_base_acceptance(self):
        self.env['PR_HEAD_SHA'] = self.base
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), 'pr_checkout_mismatch')


if __name__ == '__main__':
    unittest.main()
