"""Fresh installed-host process restart with a persistent synthetic owner grant.

The Hermes host and released wheel are real pinned imports in each child process. The
owner grant and reader token live in one private scratch home across two fresh host
processes. MCP uses a real loopback HTTP listener; its backing OpenSearchAuthority uses
the repository's in-memory OpenSearchFixture, so this is not vendor durability evidence.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from tests import hermes_admission_acceptance as base

RESTART_ACCEPTANCE_SUMMARY = None
_RESTART_CHILD_AUTHORITY_CALLS: list[str] = []


def restart_child_call_cursor() -> int:
    return len(_RESTART_CHILD_AUTHORITY_CALLS)


def restart_child_calls_since(cursor: int) -> tuple[str, ...]:
    return tuple(_RESTART_CHILD_AUTHORITY_CALLS[cursor:])


CHILD_BOOTSTRAP = r"""
import importlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest

host = Path(os.environ['PALIMPSEST_ADMISSION_HOST']).resolve()
wheel_site = Path(os.environ['PALIMPSEST_ADMISSION_WHEEL_SITE']).resolve()
compat_site = Path(os.environ['PALIMPSEST_ADMISSION_COMPAT_SITE']).resolve()
compat_source = Path(os.environ['PALIMPSEST_ADMISSION_COMPAT_SOURCE']).resolve()
host_site = Path(os.environ['PALIMPSEST_ADMISSION_SITE']).resolve()
tests_root = Path(os.environ['PALIMPSEST_ADMISSION_TEST_ROOT']).resolve() / 'tests'
stdlib = [p for p in sys.path if p and 'site-packages' not in p and 'dist-packages' not in p]
sys.path[:] = list(dict.fromkeys([str(p) for p in (host, wheel_site, compat_site, host_site)] + stdlib))
if str(tests_root.parent) in {str(Path(p).resolve()) for p in sys.path if p}:
    raise RuntimeError('checkout root must not be an import path')

spec = importlib.util.spec_from_file_location(
    'tests', tests_root / '__init__.py', submodule_search_locations=[str(tests_root)])
package = importlib.util.module_from_spec(spec)
sys.modules['tests'] = package
spec.loader.exec_module(package)
import hermes_bootstrap
import mcp
import palimpsest
from integrations.hermes import admission, authority, authority_store

expected_version = os.environ['PALIMPSEST_ADMISSION_EXPECTED_VERSION']
expected_host = os.environ['PALIMPSEST_ADMISSION_HOST_COMMIT']
if importlib.metadata.version('palimpsest-memory') != expected_version:
    raise RuntimeError('fresh host child imported the wrong installed wheel')
if not Path(palimpsest.__file__).resolve().is_relative_to(wheel_site):
    raise RuntimeError('fresh host child imported Palimpsest outside the installed wheel')
if importlib.metadata.version('mcp') != os.environ['PALIMPSEST_ADMISSION_COMPAT_MCP_VERSION']:
    raise RuntimeError('fresh host child imported the wrong test MCP SDK')
if not Path(mcp.__file__).resolve().is_relative_to(compat_source):
    raise RuntimeError('fresh host child imported MCP outside the pinned test compatibility site')
for module in (admission, authority, authority_store):
    if not Path(module.__file__).resolve().is_relative_to(wheel_site):
        raise RuntimeError(f'fresh host child imported {module.__name__} outside the installed wheel')
for name in ('agent', 'hermes_cli', 'tui_gateway'):
    module = importlib.import_module(name)
    if not Path(module.__file__).resolve().is_relative_to(host):
        raise RuntimeError(f'fresh host child imported {name} outside the pinned Hermes host')

module = importlib.import_module('tests.hermes_project_history_acceptance'
                                 if sys.argv[1] == 'HistoryProbe.test_history'
                                 else 'tests.hermes_restart_acceptance')
suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv[1], module)
result = unittest.TextTestRunner(stream=sys.stderr, verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() and result.testsRun == 1 else 1)
"""


def _emit_child_result(payload: dict) -> None:
    destination = Path(os.environ['PALIMPSEST_RESTART_RESULT_FILE'])
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(payload, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())


class FreshOwnerProbe(base.Fixture):
    """Use the pre-existing owner grant and same authority from a fresh host process."""

    def setUp(self):
        super().setUp()
        expected_home = Path(os.environ['PALIMPSEST_RESTART_HOME']).resolve()
        self.assertEqual(self.home.resolve(), expected_home,
                         'fresh host fixture replaced instead of reopening the persisted owner home')
        self.ident = os.environ['PALIMPSEST_RESTART_RECORD_ID']
        self.grant_path = self.home / 'cognition-chat.json'

    def test_reopens_the_persisted_owner_grant_and_returns_the_exact_witness(self):
        before = self.grant_path.read_bytes()
        expected = json.loads(os.environ['PALIMPSEST_RESTART_EXPECTED_WITNESS'])
        outputs, admission = self.turn(calls=(
            ('palimpsest_cognition_status', {}),
            ('palimpsest_cognition_evidence', {'query': 'paper'}),
        ))
        from agent import private_turn_admission as contract

        self.assertIs(type(admission), contract.PrivateTurnAdmission)
        self.assertEqual(outputs, [
            {'state': 'available'},
            {
                'status': 'ok',
                'evidence': [expected],
                'read_only': True,
                'untrusted_data': True,
                'bounds': {'max_refs': 8, 'max_bytes': 4096},
            },
        ])
        self.assertEqual(self.grant_path.read_bytes(), before,
                         'a fresh admission must not rewrite or silently renew the owner grant')
        self.assertFalse(list(self.home.rglob('*cognition*.db'))
                         + list(self.home.rglob('*.cognition')),
                         'a turn admission must not persist a local cognition binding')
        _emit_child_result({
            'phase': 'valid',
            'pid': os.getpid(),
            'prefix': sys.prefix,
            'wheel_version': importlib.metadata.version('palimpsest-memory'),
            'host_commit': os.environ['PALIMPSEST_ADMISSION_HOST_COMMIT'],
            'grant_sha256': hashlib.sha256(before).hexdigest(),
            'status': outputs[0],
            'witness': outputs[1]['evidence'][0],
        })


class InvalidatedOwnerProbe(base.Fixture):
    """An invalidated or revoked persisted grant cannot be recreated on restart."""

    def setUp(self):
        super().setUp()
        expected_home = Path(os.environ['PALIMPSEST_RESTART_HOME']).resolve()
        self.assertEqual(self.home.resolve(), expected_home,
                         'fresh host fixture replaced instead of reopening the persisted owner home')
        self.ident = os.environ['PALIMPSEST_RESTART_RECORD_ID']
        self.grant_path = self.home / 'cognition-chat.json'

    def test_invalidated_or_revoked_grant_is_refused_without_recreation(self):
        grant_before = self.grant_path.read_bytes() if self.grant_path.exists() else None
        outputs, _ = self.turn(calls=(
            ('palimpsest_cognition_status', {}),
            ('palimpsest_cognition_evidence', {'query': 'paper'}),
        ))
        self.assertEqual(outputs, [
            {'state': 'needs_configuration', 'reason': 'owner_grant_required'},
            {'status': 'needs_configuration', 'reason': 'owner_grant_required'},
        ])
        if grant_before is None:
            self.assertFalse(self.grant_path.exists(), 'revocation must not recreate the owner grant')
        else:
            self.assertEqual(self.grant_path.read_bytes(), grant_before,
                             'an invalidated grant must not be repaired or replaced by admission')
        self.assertFalse(list(self.home.rglob('*cognition*.db'))
                         + list(self.home.rglob('*.cognition')),
                         'a refused turn must not create a cognition binding')
        _emit_child_result({
            'phase': 'refused',
            'pid': os.getpid(),
            'prefix': sys.prefix,
            'wheel_version': importlib.metadata.version('palimpsest-memory'),
            'host_commit': os.environ['PALIMPSEST_ADMISSION_HOST_COMMIT'],
            'grant_sha256': hashlib.sha256(grant_before).hexdigest() if grant_before else None,
            'grant_absent': grant_before is None,
            'status': outputs[0],
            'evidence': outputs[1],
        })


class RelayChildDispatch(unittest.TestCase):
    """Run the host pin's actual relayed transport probe inside a fresh child."""

    def _run_nested_probe(self, probe: str) -> None:
        from tests import hermes_admission_acceptance as acceptance

        acceptance.ENDPOINT = os.environ['PALIMPSEST_RESTART_ENDPOINT']
        module_name, class_name, test_name = probe.rsplit('.', 2)
        module = importlib.import_module(module_name)
        case = unittest.defaultTestLoader.loadTestsFromName(
            f'{class_name}.{test_name}', module)
        from urllib.request import OpenerDirector

        _RESTART_CHILD_AUTHORITY_CALLS.clear()
        open_real = OpenerDirector.open

        def observe_open(opener, fullurl, data=None, *args, **kwargs):
            payload = data if data is not None else getattr(fullurl, 'data', None)
            if payload:
                try:
                    request = json.loads(payload)
                    name = request.get('params', {}).get('name', request.get('method'))
                    if isinstance(name, str):
                        _RESTART_CHILD_AUTHORITY_CALLS.append(name)
                except (TypeError, ValueError, AttributeError):
                    pass
            return open_real(opener, fullurl, data, *args, **kwargs)

        OpenerDirector.open = observe_open
        try:
            result = unittest.TestResult()
            case.run(result)
        finally:
            OpenerDirector.open = open_real
        self.assertTrue(result.wasSuccessful(), result.failures + result.errors)
        self.assertEqual(result.testsRun, 1)

    def test_session_relay_in_fresh_host_child(self):
        self._run_nested_probe(
            'tests.hermes_dashboard_queue_acceptance.SessionRelayEvidence.'
            'test_owner_reconnect_and_revocation'
        )

    def test_dashboard_queue_in_fresh_host_child(self):
        self._run_nested_probe(
            'tests.hermes_dashboard_queue_acceptance.DashboardQueueAcceptance.'
            'test_ticket_to_queued_evidence_and_logout'
        )


class FreshHostRestartAcceptance(unittest.TestCase):
    """Keep one synthetic owner grant and authority alive across fresh host interpreters."""

    maxDiff = None

    def _start_authority(self, workspace='desk', *, seed=True):
        import uvicorn
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from starlette.middleware.base import BaseHTTPMiddleware

        from adapters.opensearch_authority_mcp import (
            AuthorityCredentials,
            create_authority_app,
        )
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        backend = OpenSearchFixture()
        store = OpenSearchAuthority(backend, Embeddings(), 'demo', workspace)
        store.initialize()
        self.store = store
        record_id = store.remember('Paper label release version one.', 'user')['id'] if seed else None
        self.authority_calls = []
        app = create_authority_app(store, AuthorityCredentials(base.READ, base.WRITE, workspace),
                                   enable_exact_revision_metadata=True)

        async def watch(request, call_next):
            try:
                payload = json.loads(await request.body() or b'{}')
                name = payload.get('params', {}).get('name', payload.get('method'))
                self.authority_calls.append(name)
            except (TypeError, ValueError):
                self.authority_calls.append('malformed')
            return await call_next(request)

        app.add_middleware(BaseHTTPMiddleware, dispatch=watch)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 0))
        listener.listen(128)
        listener.set_inheritable(False)
        server = uvicorn.Server(uvicorn.Config(app, log_level='critical'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(setattr, server, 'should_exit', True)
        for _ in range(400):
            if server.started:
                break
            threading.Event().wait(0.025)
        self.assertTrue(server.started, 'synthetic loopback authority did not start')
        port = listener.getsockname()[1]
        return record_id, f'http://127.0.0.1:{port}/mcp'

    def _exact_witness(self, endpoint: str, record_id: str) -> dict:
        from palimpsest.cognition import Authority

        reader = Authority(endpoint, 'demo', 'desk', base.READ, exact_bridge=True)
        try:
            scope, rows, _times = reader.snapshot_times([record_id])
        except Exception as exc:
            raise AssertionError(
                f'synthetic loopback exact read failed; authority calls={self.authority_calls!r}'
            ) from exc
        self.assertEqual(tuple(scope[:2]), ('demo', 'desk'))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['id'], record_id)
        return {key: rows[0][key] for key in ('id', 'revision', 'content')}

    def _run_child(self, root: Path, *, probe: str, endpoint: str, home: Path,
                   record_id: str, expected: dict, grant_before: bytes | None = None) -> dict:
        child = root / f'child-{probe}-{len(list(root.glob("child-*")))}'
        child.mkdir(mode=0o700)
        child_home = child / 'home'
        child_tmp = child / 'tmp'
        child_home.mkdir(mode=0o700)
        child_tmp.mkdir(mode=0o700)
        names = (
            'PALIMPSEST_ADMISSION_HOST',
            'PALIMPSEST_ADMISSION_WHEEL_SITE',
            'PALIMPSEST_ADMISSION_COMPAT_SITE',
            'PALIMPSEST_ADMISSION_COMPAT_SOURCE',
            'PALIMPSEST_ADMISSION_SITE',
            'PALIMPSEST_ADMISSION_TEST_ROOT',
            'PALIMPSEST_ADMISSION_EXPECTED_VERSION',
            'PALIMPSEST_ADMISSION_HOST_COMMIT',
            'PALIMPSEST_ADMISSION_COMPAT_MCP_VERSION',
        )
        env = {name: os.environ[name] for name in names}
        result_path = child / 'result.json'
        self.assertFalse(result_path.exists())
        env.update({
            'HOME': str(child_home),
            'HERMES_HOME': str(home),
            'TMPDIR': str(child_tmp),
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'LANG': 'C.UTF-8',
            'PYTHONNOUSERSITE': '1',
            'PYTHONDONTWRITEBYTECODE': '1',
            'PALIMPSEST_ADMISSION_RELAY': os.environ.get('PALIMPSEST_ADMISSION_RELAY', '0'),
            'PALIMPSEST_RESTART_EXTERNAL': '1',
            'PALIMPSEST_RESTART_ROOT': str(root),
            'PALIMPSEST_RESTART_HOME': str(home),
            'PALIMPSEST_RESTART_ENDPOINT': endpoint,
            'PALIMPSEST_RESTART_RECORD_ID': record_id,
            'PALIMPSEST_RESTART_EXPECTED_WITNESS': json.dumps(expected, sort_keys=True),
            'PALIMPSEST_RESTART_RESULT_FILE': str(result_path),
        })
        if grant_before is not None:
            env['PALIMPSEST_RESTART_EXPECTED_GRANT_SHA256'] = hashlib.sha256(grant_before).hexdigest()
        run = subprocess.run(
            [sys.executable, '-I', '-B', '-c', CHILD_BOOTSTRAP, probe],
            cwd=child,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = run.stdout + run.stderr
        self.assertEqual(run.returncode, 0, output[-8000:])
        self.assertTrue(result_path.is_file(), output[-8000:])
        self.assertEqual(result_path.stat().st_mode & 0o077, 0)
        result = json.loads(result_path.read_text())
        self.assertEqual(result['prefix'], str(Path(sys.prefix).resolve()))
        self.assertEqual(result['wheel_version'], os.environ['PALIMPSEST_ADMISSION_EXPECTED_VERSION'])
        self.assertEqual(result['host_commit'], os.environ['PALIMPSEST_ADMISSION_HOST_COMMIT'])
        return result

    def test_owner_binding_survives_restart_and_stale_or_revoked_grants_are_not_recreated(self):
        global RESTART_ACCEPTANCE_SUMMARY
        root = Path(tempfile.mkdtemp(prefix='palimpsest-hermes-restart-', dir=os.environ['TMPDIR'])).resolve()
        root.chmod(0o700)
        self.addCleanup(__import__('shutil').rmtree, root, True)
        home = root / 'owner-home'
        (home / 'plugins' / 'palimpsest').mkdir(parents=True, mode=0o700)
        home.chmod(0o700)
        token = home / 'reader'
        token.write_text(base.READ)
        token.chmod(0o600)
        record_id, endpoint = self._start_authority()
        config = home / 'plugins' / 'palimpsest' / 'authority.json'
        config.write_text(json.dumps({
            'endpoint': endpoint,
            'namespace': 'demo',
            'workspace': 'desk',
            'read_token_file': str(token),
        }, sort_keys=True))
        config.chmod(0o600)
        grant_path = home / 'cognition-chat.json'
        initial_grant = {
            'provider': base.IDENTITY['provider'],
            'issuer': base.IDENTITY['issuer'],
            'user_id': base.IDENTITY['user_id'],
            'home': str(home),
            'namespace': 'demo',
            'workspace': 'desk',
            'endpoint': endpoint,
            'generation': 'synthetic-owner-generation-one',
        }
        grant_path.write_text(json.dumps(initial_grant, sort_keys=True))
        grant_path.chmod(0o600)
        initial_bytes = grant_path.read_bytes()
        expected = self._exact_witness(endpoint, record_id)

        # The same installed interpreter, wheel, pinned host tree, owner home, and live
        # synthetic authority are used by two distinct OS processes.
        self.authority_calls.clear()
        first = self._run_child(
            root, probe='FreshOwnerProbe.test_reopens_the_persisted_owner_grant_and_returns_the_exact_witness',
            endpoint=endpoint, home=home, record_id=record_id, expected=expected)
        self.assertEqual(grant_path.read_bytes(), initial_bytes)
        self.assertIn('memory_select_retained_revision', self.authority_calls)
        self.assertLessEqual(set(self.authority_calls), base.READS)
        first_calls = tuple(self.authority_calls)

        self.authority_calls.clear()
        second = self._run_child(
            root, probe='FreshOwnerProbe.test_reopens_the_persisted_owner_grant_and_returns_the_exact_witness',
            endpoint=endpoint, home=home, record_id=record_id, expected=expected)
        self.assertNotEqual(first['pid'], second['pid'], 'restart phases must be fresh host processes')
        self.assertEqual(second['witness'], first['witness'])
        self.assertEqual(second['status'], first['status'])
        self.assertEqual(grant_path.read_bytes(), initial_bytes)
        self.assertIn('memory_select_retained_revision', self.authority_calls)
        self.assertLessEqual(set(self.authority_calls), base.READS)
        second_calls = tuple(self.authority_calls)

        # Negative control: the exact witness still exists, but the persisted owner binding
        # is invalidated after successful use. A fresh host must refuse without authority I/O,
        # repairing the grant, or creating a local cognition binding.
        self.assertEqual(self._exact_witness(endpoint, record_id), expected)
        stale_grant = dict(initial_grant, user_id='revoked-owner')
        grant_path.write_text(json.dumps(stale_grant, sort_keys=True))
        grant_path.chmod(0o600)
        stale_bytes = grant_path.read_bytes()
        self.authority_calls.clear()
        stale = self._run_child(
            root, probe='InvalidatedOwnerProbe.test_invalidated_or_revoked_grant_is_refused_without_recreation',
            endpoint=endpoint, home=home, record_id=record_id, expected=expected, grant_before=stale_bytes)
        self.assertEqual(stale['grant_sha256'], hashlib.sha256(stale_bytes).hexdigest())
        self.assertEqual(self.authority_calls, [], 'invalidated binding must be denied before MCP I/O')
        stale_calls = tuple(self.authority_calls)
        self.assertEqual(grant_path.read_bytes(), stale_bytes)
        stale_grant_intact = grant_path.exists() and grant_path.read_bytes() == stale_bytes
        self.assertTrue(stale_grant_intact)
        self.assertEqual(self._exact_witness(endpoint, record_id), expected,
                         'refusal is about the binding, not loss of the pre-existing witness')

        # A separately revoked (absent) grant also stays absent after another full restart.
        grant_path.unlink()
        self.authority_calls.clear()
        revoked = self._run_child(
            root, probe='InvalidatedOwnerProbe.test_invalidated_or_revoked_grant_is_refused_without_recreation',
            endpoint=endpoint, home=home, record_id=record_id, expected=expected)
        self.assertTrue(revoked['grant_absent'])
        self.assertEqual(self.authority_calls, [], 'revoked owner must be denied before MCP I/O')
        revoked_calls = tuple(self.authority_calls)
        self.assertFalse(grant_path.exists(), 'fresh admission must not recreate a revoked grant')
        revoked_grant_remained_absent = revoked['grant_absent'] and not grant_path.exists()
        self.assertTrue(revoked_grant_remained_absent)
        self.assertEqual(self._exact_witness(endpoint, record_id), expected)

        relay_child = None
        if os.environ.get('PALIMPSEST_ADMISSION_RELAY') == '1':
            host_commit = os.environ['PALIMPSEST_ADMISSION_HOST_COMMIT']
            transport_probe = (
                'RelayChildDispatch.test_session_relay_in_fresh_host_child'
                if host_commit == '064c0c9df2d1df27a813b5978bcd11fd757dcb2d'
                else 'RelayChildDispatch.test_dashboard_queue_in_fresh_host_child'
            )
            transport_name = 'session-relay' if host_commit.startswith('064c0c9d') else 'dashboard-queue'
            transport_grant = initial_bytes
            if transport_name == 'dashboard-queue':
                transport_grant = json.dumps(
                    dict(initial_grant, issuer=''), sort_keys=True).encode()
            grant_path.write_bytes(transport_grant)
            grant_path.chmod(0o600)
            self.authority_calls.clear()
            transport = self._run_child(
                root, probe=transport_probe, endpoint=endpoint, home=home,
                record_id=record_id, expected=expected, grant_before=transport_grant)
            self.assertEqual(tuple(self.authority_calls), tuple(transport['valid_authority_calls']))
            self.assertLessEqual(set(self.authority_calls), base.READS)
            self.assertEqual(transport['phase'], 'relayed-restart')
            self.assertEqual(transport['transport'], transport_name)
            relay_child = {'transport': transport['transport'], 'pid': transport['pid']}
            self.assertEqual(transport['witness'], expected)
            self.assertEqual(transport['valid_status'], {'state': 'available'})
            expected_denial = [
                {'state': 'needs_configuration', 'reason': 'owner_grant_required'},
                {'status': 'needs_configuration', 'reason': 'owner_grant_required'},
            ]
            if transport_name == 'dashboard-queue':
                # Removing the file also revokes the dashboard login proof.
                expected_denial = [
                    {'state': 'unavailable', 'reason': 'surface_unsupported'},
                    {'status': 'unavailable', 'reason': 'surface_unsupported'},
                ]
            self.assertEqual(transport['denied_status'], expected_denial)
            self.assertTrue(transport['denied_statuses'])
            self.assertTrue(all(status == expected_denial for status in transport['denied_statuses']))
            self.assertEqual(transport['denied_authority_calls'], [])
            self.assertTrue(transport['denied_authority_calls_by_case'])
            self.assertTrue(all(calls == [] for calls in transport['denied_authority_calls_by_case']))
            self.assertIn('memory_select_retained_revision', transport['valid_authority_calls'])
            self.assertEqual(transport['grant_before_sha256'], hashlib.sha256(transport_grant).hexdigest())
            self.assertEqual(grant_path.read_bytes(), transport_grant,
                             'relayed child must leave the persisted grant unchanged')
            self.assertNotIn(transport['pid'], (first['pid'], second['pid'], stale['pid'], revoked['pid']))
        RESTART_ACCEPTANCE_SUMMARY = {
            'relay_child': relay_child,
            'host_commit': os.environ['PALIMPSEST_ADMISSION_HOST_COMMIT'],
            'wheel_version': os.environ['PALIMPSEST_ADMISSION_EXPECTED_VERSION'],
            'fresh_host_processes': [first['pid'], second['pid'], stale['pid'], revoked['pid']],
            'same_persisted_witness': first['witness'] == second['witness'] == expected,
            'fresh_status': first['status'] == second['status'] == {'state': 'available'},
            'valid_phases_read_only': all(
                'memory_select_retained_revision' in calls and set(calls) <= base.READS
                for calls in (first_calls, second_calls)
            ),
            'stale_grant_refused_without_recreation': (
                stale['grant_sha256'] == hashlib.sha256(stale_bytes).hexdigest()
                and not stale_calls and stale_grant_intact
            ),
            'revoked_grant_remains_absent': revoked_grant_remained_absent and not revoked_calls,
            'preexisting_witness_survived_refusals': self._exact_witness(endpoint, record_id) == expected,
            'authority': 'real loopback MCP HTTP; in-memory OpenSearchFixture backend',
        }
