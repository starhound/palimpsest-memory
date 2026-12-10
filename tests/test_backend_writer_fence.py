"""Cooperative SQLite update fencing, with independent writer processes."""

import fcntl
import json
import os
import selectors
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from adapters.global_http import serve
from palimpsest import operator_mode


ROOT = Path(__file__).resolve().parents[1]
WRITER = """
import sys
from palimpsest.store import Store
store = Store(sys.argv[1], initialize=False)
with store.transaction():
    store.remember('record committed before fence', 'fixture')
    print('admitted', flush=True)
    if input() != 'commit':
        raise RuntimeError('fixture did not authorize commit')
"""
TRANSITION = """
import json
import sys
from palimpsest import operator_mode
from palimpsest.service import Service
if input() != 'begin':
    raise RuntimeError('fixture did not authorize transition')
service = Service.open_database(sys.argv[1], initialize=False, force_read_only=True)
principal = service.security.authenticate(sys.argv[2], workspace='global')
lock = operator_mode._lock
def signal_exclusive(path, **kwargs):
    print('attempting', flush=True)
    return lock(path, **kwargs)
operator_mode._lock = signal_exclusive
result = service.configure_service_mode('degraded_read_only', 'fixture fence', 0, principal)
print(json.dumps(result), flush=True)
input()  # The parent terminates this transition owner without normal cleanup.
"""
LOCAL_WRITE = """
import sys
from palimpsest.service import DegradedReadOnlyError
from palimpsest.store import Store
try:
    Store(sys.argv[1], initialize=sys.argv[2] == 'startup').remember('blocked local write', 'fixture')
except DegradedReadOnlyError as exc:
    print(exc.code)
else:
    print('write admitted')
"""


@unittest.skipUnless(sys.platform.startswith('linux'), 'managed fence fixture requires Linux')
class BackendWriterFenceTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.db = self.root / 'authority.sqlite3'
        self.mode = operator_mode.default_path(self.db)
        self.override = self.root / 'other-mode.json'
        self.token = 'disposable-fence-fixture'
        self.env = {'HOME': str(self.root), 'PYTHONPATH': str(ROOT)}
        self.opener = build_opener(ProxyHandler({}))

    @contextmanager
    def child(self, script, *, override=False):
        env = dict(self.env)
        if override:
            env['PALIMPSEST_SERVICE_MODE_FILE'] = str(self.override)
        with subprocess.Popen(
            [sys.executable, '-u', '-c', script, str(self.db), self.token],
            cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        ) as proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)

    def line(self, proc):
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(timeout=10), 'child did not report readiness')
        value = proc.stdout.readline()
        if not value:
            self.fail(proc.communicate(timeout=10)[1])
        return value.strip()

    def request(self, server, operation, args=None):
        req = Request(
            f'http://127.0.0.1:{server.server_port}/v1/dispatch',
            data=json.dumps({'operation': operation, 'args': args or {}}).encode(),
            headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'},
        )
        try:
            with self.opener.open(req, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def test_fence_waits_for_admitted_writer_and_survives_transition_process_death(self):
        # The parent listener holds a normal-mode Service open across the flip.
        with patch.dict(os.environ, self.env, clear=True):
            server = serve(self.db, '127.0.0.1', 0, self.token)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(5)))
        self.assertEqual(self.request(server, 'health')[0], 200)
        with self.child(WRITER, override=True) as writer, self.child(TRANSITION) as transition:
            # Start the transition only after the writer signals that its SQLite
            # transaction and Store lease are already held.
            self.assertEqual(self.line(writer), 'admitted')
            with Path(str(self.mode) + '.lock').open('rb') as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            transition.stdin.write('begin\n')
            transition.stdin.flush()
            self.assertEqual(self.line(transition), 'attempting')
            with selectors.DefaultSelector() as selector:
                selector.register(transition.stdout, selectors.EVENT_READ)
                self.assertFalse(selector.select(timeout=0.25), 'transition overtook admitted writer')
            self.assertFalse(self.mode.exists())
            writer.stdin.write('commit\n')
            writer.stdin.flush()
            _, err = writer.communicate(timeout=10)
            self.assertEqual(writer.returncode, 0, err)
            result = json.loads(self.line(transition))
            self.assertEqual((result['desired_mode'], result['revision']), ('degraded_read_only', 1))
            transition.kill()
            self.assertLess(transition.wait(timeout=10), 0)

        persisted = self.mode.read_bytes()
        self.assertEqual(operator_mode.read(self.mode)['revision'], 1)
        before = self.db.read_bytes()
        status, reply = self.request(server, 'remember', {'content': 'blocked HTTP write', 'source': 'fixture'})
        self.assertEqual((status, reply['error']['code']), (503, 'degraded_read_only'))
        for stage in ('startup', 'write'):
            for override in (False, True):
                with self.subTest(stage=stage, override=override):
                    env = dict(self.env)
                    if override:
                        env['PALIMPSEST_SERVICE_MODE_FILE'] = str(self.override)
                    local = subprocess.run(
                        [sys.executable, '-c', LOCAL_WRITE, str(self.db), stage],
                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(local.returncode, 0, local.stderr)
                    self.assertEqual(local.stdout.strip(), 'degraded_read_only')
        stale = subprocess.run(
            [sys.executable, '-m', 'palimpsest.cli', '--db', str(self.db),
             'service-mode-configure', '--token', self.token, '--desired-mode', 'normal',
             '--reason', 'stale reopen', '--expected-revision', '0'],
            cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn('service mode revision changed', stale.stderr)
        self.assertEqual(self.mode.read_bytes(), persisted)
        self.assertEqual(self.db.read_bytes(), before)
        with closing(sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True)) as db:
            self.assertEqual(db.execute("SELECT content FROM memories").fetchall(), [('record committed before fence',)])
