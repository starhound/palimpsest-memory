"""Private Webapp turn admission, driven through the real Hermes turn, dispatch and provider.

Run only by ``tests/test_hermes_private_turn_admission.py``, in a subprocess whose ``PYTHONPATH`` is a
Hermes checkout *prepared by this repository's own preparer* (``prepare_admission_host``). What is REAL
here: Hermes' ``_run_prompt_submit`` turn body (admission is minted and released by the patched
``run_body``), ``WSTransport``, the browser-credential socket tracking and its revocation
(``browser_credential.rotate``), ``FanoutTransport``, the tool-dispatch executors, ``MemoryManager``
and its caller-scope checks, this repository's provider, the cognition bridge and engine, and an MCP
authority app (``create_authority_app``) reached over the real client with exact-revision metadata.
What is SYNTHETIC: the in-memory OpenSearch fixture, the browser's WebSocket object, the model (the
turn's ``run_conversation`` makes the tool calls a model would), and the identity provider.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
import tempfile
import threading
import types
import unittest
from collections import Counter
from contextlib import ExitStack
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest import mock
from urllib.request import OpenerDirector
from urllib.response import addinfourl

for _extra in filter(None, os.environ.get('PALIMPSEST_ADMISSION_SITE', '').split(os.pathsep)):
    if _extra not in sys.path:
        sys.path.append(_extra)

ENDPOINT = 'http://127.0.0.1:15301/mcp'
READ, WRITE = 'r' * 32, 'w' * 32
READS = {'initialize', 'notifications/initialized', 'tools/list', 'memory_health', 'memory_inspect',
         'memory_search_hybrid', 'memory_browse', 'memory_select_retained_revision'}
IDENTITY = {'user_id': 'owner-1', 'provider': 'basic', 'issuer': 'https://issuer.example.invalid'}


def require_exact_case_ids(expected, actual, *, label='case'):
    expected, actual = tuple(expected), tuple(actual)
    if not expected:
        raise AssertionError(f'{label} inventory must not be empty')
    if any(not isinstance(case_id, str) or not case_id for case_id in expected + actual):
        raise AssertionError(f'{label} inventory contains an invalid ID')
    if len(set(expected)) != len(expected):
        raise AssertionError(f'{label} expectation contains duplicate IDs')
    if len(set(actual)) != len(actual):
        raise AssertionError(f'{label} result contains duplicate IDs')
    if Counter(actual) != Counter(expected):
        raise AssertionError(f'{label} inventory mismatch: expected={expected!r} actual={actual!r}')


class Browser:
    """A synthetic browser socket whose admission is tracked by the real Webapp machinery."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(30)
        self.loop.close()

    def socket(self, identity=IDENTITY, *, tracked=True, binding=None):
        from hermes_cli import browser_credential, web_session_sockets
        from tui_gateway.ws import WSTransport

        class Socket:
            headers = {}
            closed = []

            async def close(self, code=1000, reason=''):
                self.closed.append(code)

        ws = Socket()
        if tracked:
            done, bound = threading.Event(), binding or browser_credential.generation()
            self.loop.call_soon_threadsafe(lambda: (web_session_sockets.track(ws, bound), done.set()))
            assert done.wait(30)
        return WSTransport(ws, self.loop, auth_identity=None if identity is None else dict(identity))


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import hermes_bootstrap  # noqa: F401 - process boot before the server's import graph
        import persistence.sqlite  # noqa: F401
        from tui_gateway import server
        from hermes_cli import browser_credential

        browser_credential.generation()  # imports the web server once, before any thread is patched
        cls.server = server
        cls.browser = Browser()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()

    def setUp(self):
        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from starlette.testclient import TestClient
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        stack = self.enterContext(ExitStack())
        self.calls = []
        self.during = {}
        external = os.environ.get('PALIMPSEST_RESTART_EXTERNAL') == '1'
        if external:
            self.root = Path(os.environ['PALIMPSEST_RESTART_ROOT']).resolve()
            self.home = Path(os.environ['PALIMPSEST_RESTART_HOME']).resolve()
            if not self.home.is_relative_to(self.root):
                raise AssertionError('restart owner home must be inside the private fixture root')
            self.ident = os.environ['PALIMPSEST_RESTART_RECORD_ID']
            token = self.home / 'reader'
            config = self.home / 'plugins' / 'palimpsest' / 'authority.json'
            if not token.is_file() or not config.is_file():
                raise AssertionError('fresh host process requires the pre-existing owner authority config')
            if token.stat().st_mode & 0o077 or config.stat().st_mode & 0o077:
                raise AssertionError('restart fixture credentials and config must be owner-private')
            settings = json.loads(config.read_text())
            if settings.get('endpoint') != os.environ['PALIMPSEST_RESTART_ENDPOINT']:
                raise AssertionError('fresh host process did not reopen the pinned loopback authority')
            stack.enter_context(mock.patch.dict(os.environ, {'HERMES_HOME': str(self.home)}))
        else:
            self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
            self.home = self.root / 'home'
            (self.home / 'plugins' / 'palimpsest').mkdir(parents=True)
            stack.enter_context(mock.patch.dict(os.environ, {'HERMES_HOME': str(self.home)}))
            os.environ.pop('PALIMPSEST_COGNITION', None)
            token = self.home / 'reader'
            token.write_text(READ)
            token.chmod(0o600)
            config = self.home / 'plugins' / 'palimpsest' / 'authority.json'
            config.write_text(json.dumps(dict(endpoint=ENDPOINT, namespace='demo', workspace='desk',
                                              read_token_file=str(token))))
            config.chmod(0o600)
            self.store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'demo', 'desk')
            self.store.initialize()
            self.ident = self.store.remember('Paper label release version one.', 'user')['id']
            app = create_authority_app(self.store, AuthorityCredentials(READ, WRITE, 'desk'),
                                       enable_exact_revision_metadata=True)
            self.mcp = self.enterContext(
                TestClient(app, base_url=ENDPOINT, client=('127.0.0.1', 12345)))

            def local(request, *, timeout):
                payload = json.loads(request.data)
                name = payload.get('params', {}).get('name', payload['method'])
                self.calls.append(name)
                reply = self.mcp.post(ENDPOINT, content=request.data, headers=dict(request.header_items()))
                headers = Message()
                headers['Content-Type'] = reply.headers['content-type']
                if name in self.during:
                    self.during.pop(name)()
                return addinfourl(BytesIO(reply.content), headers, ENDPOINT, reply.status_code)

            self.enterContext(mock.patch.object(OpenerDirector, 'open', side_effect=local))
        self.grant_path = self.home / 'cognition-chat.json'
        if not external:
            self.grant()
        self.provider, self.manager = self.start_provider()
        for name, value in (('_emit', lambda *a, **k: None), ('_wire_callbacks', lambda sid: None),
                            ('_sync_agent_model_with_config', lambda sid, session: None),
                            ('_session_cwd', lambda session: str(self.root)),
                            ('_register_session_cwd', lambda session: None),
                            ('_tts_stream_begin', lambda: None),
                            ('_sync_session_key_after_compress', lambda *a, **k: None),
                            ('_get_usage', lambda agent: {})):
            self.enterContext(mock.patch.object(self.server, name, value))

        real_thread = threading.Thread

        class Inline:
            """Run only the turn worker inline; every other thread (executors, loops) stays real."""

            def __new__(cls, target=None, daemon=None, args=(), kwargs=None, name=None, **rest):
                if not str(name or '').startswith(('prompt-turn-', 'prompt-submit-')):
                    return real_thread(target=target, daemon=daemon, args=args, kwargs=kwargs, name=name, **rest)
                return super().__new__(cls)

            def __init__(self, target=None, daemon=None, args=(), kwargs=None, name=None, **rest):
                self.target, self.args, self.kwargs = target, args, kwargs or {}

            def start(self):
                self.target(*self.args, **self.kwargs)

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        self.enterContext(mock.patch.object(self.server.threading, 'Thread', Inline))

    # -- helpers ------------------------------------------------------------------------------

    def grant(self, **override):
        grant = dict(provider=IDENTITY['provider'], issuer=IDENTITY['issuer'], user_id=IDENTITY['user_id'],
                     home=str(self.home), namespace='demo', workspace='desk', endpoint=ENDPOINT,
                     generation='one')
        grant.update(override)
        self.grant_path.write_text(json.dumps(grant))
        self.grant_path.chmod(0o600)

    def start_provider(self):
        from agent.memory_manager import MemoryManager
        from integrations.hermes.authority import PalimpsestProvider

        provider = PalimpsestProvider()
        manager = MemoryManager()
        manager.add_provider(provider)
        manager.initialize_all('sess-1', hermes_home=str(self.home), platform='tui', agent_context='primary')
        self.assertTrue(manager.has_tool('palimpsest_cognition_evidence'))
        return provider, manager

    def session(self, transport, agent, **extra):
        return {'agent': agent, 'session_key': 'gw-session-key', 'history': [],
                'history_lock': threading.Lock(), 'history_version': 0, 'running': False,
                'attached_images': [], 'image_counter': 0, 'cols': 80, 'slash_worker': None,
                'show_reasoning': False, 'tool_progress_mode': 'all', 'inflight_turn': None,
                'transport': transport, **extra}

    def turn(self, transport=None, *, calls=(('palimpsest_cognition_evidence', {'query': 'paper'}),),
             path='invoke', before=None, session=None, agent=None, text='what paper label',
             turn_author=None, display_kind=None, reuse_agent=False, render_tool=None):
        """Run one real host prompt turn whose model makes *calls*; return their JSON outputs.

        ``reuse_agent`` runs the turn on the agent object of the previous turn (a session's agent outlives
        its turns), so a later turn is bound on the very agent an earlier turn's tool thread still holds."""
        from agent import private_turn_admission as contract
        from agent.inline_tool_executors import resolve_invoke_tool_executor

        outputs, seen = [], []
        transport = self.browser.socket() if transport is None else transport

        def run_conversation(*args, **kw):
            seen.append(contract.of(agent))
            if before:
                before()
            for name, arguments in calls:
                if path == 'invoke':
                    out = resolve_invoke_tool_executor(agent, name)(agent, dict(arguments), None)
                else:
                    from agent.tool_executor import _ToolCallRef, _resolve_sequential_dispatch
                    ref = _ToolCallRef(name, dict(arguments), 'task', 'call-1', [])
                    out = _resolve_sequential_dispatch(agent, ref, []).execute(dict(arguments))
                if render_tool is not None:
                    out = render_tool(agent, name, out)
                outputs.append(json.loads(out))
            return {'final_response': 'done'}

        if reuse_agent:
            agent = self.agent
            agent.run_conversation = run_conversation
        else:
            agent = types.SimpleNamespace(session_id='agent-sid', _memory_manager=self.manager,
                                          _gateway_session_key='', run_conversation=run_conversation,
                                          clear_interrupt=lambda: None,
                                          _should_emit_quiet_tool_messages=lambda *a, **k: False,
                                          **(agent or {}))
        self.agent = agent
        record = self.session(transport, agent, **(session or {}))
        with mock.patch.dict(self.server._sessions, {'ui-sid': record}):
            self.server._run_prompt_submit('rid', 'ui-sid', record, text, turn_author=turn_author,
                                           display_kind=display_kind)
        self.assertIsNone(contract.of(agent), 'the host releases the admission when the turn ends')
        return outputs, seen[0] if seen else None

    def evidence_calls(self):
        return [name for name in self.calls if name not in ('initialize', 'notifications/initialized')]

    def assertNoAuthorityTraffic(self):
        self.assertEqual(self.calls, [])

    def assertMinimalSurfaceRefusal(self, result):
        self.assertEqual(result, {'status': 'unavailable', 'reason': 'surface_unsupported'})
        self.assertNoAuthorityTraffic()

    def assertRefused(self, result, status, reason=None):
        self.assertEqual(result.get('status'), status, result)
        if reason:
            self.assertEqual(result.get('reason'), reason, result)
        self.assertNotIn('evidence', result)
        self.assertNotIn(self.ident, json.dumps(result))


class AdmittedTurn(Fixture):
    def test_real_turn_returns_bounded_exact_read_only_evidence_on_both_dispatch_paths(self):
        for path in ('invoke', 'sequential'):
            with self.subTest(path=path):
                self.calls.clear()
                outputs, admission = self.turn(path=path)
                from agent import private_turn_admission as contract
                self.assertIs(type(admission), contract.PrivateTurnAdmission)
                self.assertEqual((admission.provider, admission.user_id), ('basic', 'owner-1'))
                result = outputs[0]
                self.assertEqual(result['status'], 'ok', result)
                self.assertEqual([e['id'] for e in result['evidence']], [self.ident])
                self.assertRegex(result['evidence'][0]['revision'], r'^[a-f0-9]{64}$')
                self.assertIn('Paper label', result['evidence'][0]['content'])
                self.assertEqual(set(result['evidence'][0]), {'id', 'revision', 'content'})
                self.assertTrue(result['read_only'] and result['untrusted_data'])
                self.assertEqual(result['bounds'], {'max_refs': 8, 'max_bytes': 4096})
                self.assertIn('memory_select_retained_revision', self.calls)
                self.assertLessEqual(set(self.calls), READS, 'only read tools reach the authority')

    def test_no_binding_capture_or_write_results_from_a_turn(self):
        self.turn()
        self.assertFalse(list(self.root.rglob('*cognition*.db')) + list(self.root.rglob('*.cognition')))
        self.assertEqual(sorted(p.name for p in self.home.rglob('*') if 'cognition' in p.name),
                         ['cognition-chat.json'])
        self.assertLessEqual(set(self.calls), READS)

    def test_admission_is_not_model_visible_or_selectable(self):
        schema = next(s for s in self.provider.get_tool_schemas() if s['name'] == 'palimpsest_cognition_evidence')
        self.assertEqual(set(schema['parameters']['properties']), {'query'})
        self.assertFalse(schema['parameters']['additionalProperties'])
        hostile = {'query': 'paper', 'actor': 'x', 'scope': 'y', 'namespace': 'other',
                   'turn_admission': {'provider': 'basic', 'user_id': 'owner-1'}}
        outputs, _ = self.turn(calls=(('palimpsest_cognition_evidence', hostile),))
        self.assertEqual(outputs[0], {'status': 'invalid_request'})
        self.assertNoAuthorityTraffic()
        for bad in ({}, {'query': ''}, {'query': 'x' * 513}, {'query': 5}):
            outputs, _ = self.turn(calls=(('palimpsest_cognition_evidence', bad),))
            self.assertEqual(outputs[0], {'status': 'invalid_request'})
        self.assertNoAuthorityTraffic()

    def test_status_tool_is_honest_about_the_turn(self):
        outputs, _ = self.turn(calls=(('palimpsest_cognition_status', {}),))
        self.assertEqual(outputs[0], {'state': 'available'})
        self.grant_path.unlink()
        outputs, _ = self.turn(calls=(('palimpsest_cognition_status', {}),))
        self.assertEqual(outputs[0], {'state': 'needs_configuration', 'reason': 'owner_grant_required'})
        self.assertNoAuthorityTraffic()

    def test_turn_call_limit(self):
        outputs, _ = self.turn(calls=(('palimpsest_cognition_evidence', {'query': 'paper'}),) * 9)
        self.assertEqual([o['status'] for o in outputs], ['ok'] * 8 + ['unavailable'])
        self.assertEqual(outputs[-1].get('reason'), 'turn_limit')

    def test_no_match_is_an_honest_empty_ok(self):
        outputs, _ = self.turn(calls=(('palimpsest_cognition_evidence', {'query': 'zzzz qqqq'}),))
        self.assertEqual(outputs[0]['status'], 'ok', outputs)
        self.assertEqual(outputs[0]['evidence'], [])


class UnsupportedSurfaces(Fixture):
    def refused(self, outputs, reason='surface_unsupported'):
        self.assertRefused(outputs[0], 'unavailable', reason)
        self.assertNoAuthorityTraffic()

    def test_cli_and_platform_paths_have_no_admission(self):
        from agent.inline_tool_executors import resolve_invoke_tool_executor

        agent = types.SimpleNamespace(_memory_manager=self.manager, _gateway_session_key='cli')
        for name, args in (('palimpsest_cognition_evidence', {'query': 'paper'}),):
            out = json.loads(resolve_invoke_tool_executor(agent, name)(agent, args, None))
            self.assertRefused(out, 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_a_forged_lookalike_admission_is_refused(self):
        class Fake:
            surface, provider, issuer, user_id = 'webapp-private', 'basic', IDENTITY['issuer'], 'owner-1'

            def current(self):
                return True

        for forged in (Fake(), {'provider': 'basic'}, 'webapp-private', object()):
            result = json.loads(self.provider.handle_tool_call(
                'palimpsest_cognition_evidence', {'query': 'paper'}, turn_admission=forged))
            self.assertRefused(result, 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_model_arguments_cannot_supply_the_admission(self):
        result = json.loads(self.provider.handle_tool_call(
            'palimpsest_cognition_evidence', {'query': 'paper', 'turn_admission': object()}))
        self.assertRefused(result, 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_shared_room_group_author_synthetic_and_subagent_turns(self):
        # Keep an admitted owner control in this same process and against this same authority.
        owner, _ = self.turn()
        self.assertEqual(owner[0].get('status'), 'ok', owner)
        self.assertEqual([row['id'] for row in owner[0].get('evidence', [])], [self.ident])
        self.assertTrue(owner[0].get('read_only') and owner[0].get('untrusted_data'))

        for extra in ({'session': {'_hosted_room_task': {'room_id': 'r'}}},
                      {'session': {'source': 'bot_room'}},
                      {'turn_author': {'id': 'someone', 'name': 'Other', 'is_bot': False}},
                      {'display_kind': 'hidden'},
                      {'agent': {'_parent_agent': object()}}):
            with self.subTest(extra=list(extra)):
                self.calls.clear()
                outputs, _ = self.turn(**extra)
                self.assertMinimalSurfaceRefusal(outputs[0])

    def test_non_webapp_transports_and_identities(self):
        from tui_gateway.transport import FanoutTransport

        cases = {
            'stdio': types.SimpleNamespace(auth_identity=None),
            'unauthenticated': self.browser.socket(identity=None),
            'native grant': self.browser.socket({'user_id': 'owner-1', 'provider': 'local'}),
            'internal credential': self.browser.socket({'user_id': 'server-internal', 'provider': 'server-internal'}),
            'untracked socket': self.browser.socket(tracked=False),
            'foreign binding': self.browser.socket(binding='0' * 64),
            'native binding': self.browser.socket(binding='native:someone'),
            'two logins': FanoutTransport(self.browser.socket(), self.browser.socket(
                {'user_id': 'someone-else', 'provider': 'basic', 'issuer': IDENTITY['issuer']})),
        }
        for name, transport in cases.items():
            with self.subTest(name):
                self.calls.clear()
                outputs, admission = self.turn(transport)
                self.refused(outputs)

    def test_a_gateway_behind_the_session_relay_is_refused_with_the_missing_contract_named(self):
        """The real Webapp path (``web_server_session_relay``) reaches the gateway as a native ticket."""
        from agent import private_turn_admission as contract
        from tui_gateway.private_turn_admission import admit_turn

        relayed = {'user_id': 'owner-uid', 'provider': 'local', 'profile_id': 'default', 'instance_id': 'i',
                   'capabilities': ['session:submit'], 'native_bootstrap': True, 'profile_scope': 'profile',
                   'relayed_login': True}
        transport = self.browser.socket(relayed)  # even a socket the browser credential tracks
        agent = types.SimpleNamespace()
        verdict = admit_turn('ui-sid', self.session(transport, agent), agent, turn_author=None,
                             display_kind=None, registered=lambda: True)
        self.assertEqual(verdict, contract.UnsupportedTurn('relayed_login_unverifiable'))
        outputs, admission = self.turn(transport)
        self.refused(outputs)
        self.assertEqual(admission.reason, 'relayed_login_unverifiable')

    def test_the_session_profile_must_be_the_providers_profile(self):
        from agent.private_turn_admission import PrivateTurnAdmission

        # The host's own caller-scope check already refuses a turn bound to another profile...
        outputs, admission = self.turn(session={'profile_home': str(self.root / 'another-profile')})
        self.assertNotEqual(outputs[0].get('status'), 'ok')
        self.assertNotIn('evidence', outputs[0])
        self.assertNoAuthorityTraffic()
        # ...and the provider independently refuses an admission minted for a different home.
        for home in (str(self.root / 'another-profile'), ''):
            elsewhere = PrivateTurnAdmission('basic', IDENTITY['issuer'], 'owner-1', 's', 't',
                                             profile_home=home, _recheck=lambda: True)
            result = json.loads(self.provider.handle_tool_call(
                'palimpsest_cognition_evidence', {'query': 'paper'}, turn_admission=elsewhere))
            self.assertRefused(result, 'unavailable', 'profile_mismatch')
        self.assertNoAuthorityTraffic()
        outputs, admission = self.turn(session={'profile_home': str(self.home)})
        self.assertEqual(outputs[0]['status'], 'ok')
        self.assertEqual(admission.profile_home, str(self.home))

    def test_a_tool_resolved_in_one_turn_gains_nothing_in_the_next(self):
        from agent.inline_tool_executors import resolve_invoke_tool_executor

        stale = []
        self.turn(calls=(), before=lambda: stale.append(
            resolve_invoke_tool_executor(self.agent, 'palimpsest_cognition_evidence')))
        # The first turn is over: its captured admission is ended.
        later, _ = self.turn(calls=(), before=lambda: stale.append(self.agent))
        out = json.loads(stale[0](self.agent, {'query': 'paper'}, None))
        self.assertRefused(out, 'unavailable', 'selection_unavailable')
        self.assertNoAuthorityTraffic()
        # A fresh turn still works, and a call resolved after any turn has nothing to borrow.
        outputs, _ = self.turn()
        self.assertEqual(outputs[0]['status'], 'ok')
        self.calls.clear()
        out = json.loads(resolve_invoke_tool_executor(self.agent, 'palimpsest_cognition_evidence')(
            self.agent, {'query': 'paper'}, None))
        self.assertRefused(out, 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_a_second_window_of_the_same_login_is_one_private_turn(self):
        from tui_gateway.transport import FanoutTransport

        outputs, _ = self.turn(FanoutTransport(self.browser.socket(), self.browser.socket()))
        self.assertEqual(outputs[0]['status'], 'ok', outputs)

    def test_an_older_host_without_the_contract_says_so(self):
        import agent as host_agent

        with mock.patch.dict(sys.modules, {'agent.private_turn_admission': None}), \
                mock.patch.object(host_agent, 'private_turn_admission', None):
            self.assertNotIn('palimpsest_cognition_evidence', [s['name'] for s in self.provider.get_tool_schemas()])
            result = json.loads(self.provider.handle_tool_call('palimpsest_cognition_evidence', {'query': 'paper'}))
            self.assertRefused(result, 'needs_configuration', 'host_admission_unavailable')
            status = json.loads(self.provider.handle_tool_call('palimpsest_cognition_status', {}))
            self.assertEqual(status, {'state': 'needs_configuration', 'reason': 'host_admission_unavailable'})
        self.assertNoAuthorityTraffic()

    def test_opt_out_removes_and_refuses_the_tool(self):
        with mock.patch.dict(os.environ, {'PALIMPSEST_COGNITION': '0'}):
            self.assertNotIn('palimpsest_cognition_evidence', [s['name'] for s in self.provider.get_tool_schemas()])
            outputs, _ = self.turn()
            self.assertEqual(outputs[0], {'status': 'disabled'})
            outputs, _ = self.turn(calls=(('palimpsest_cognition_status', {}),))
            self.assertEqual(outputs[0], {'state': 'disabled'})
        self.assertNoAuthorityTraffic()


def _binds_by_dispatch_context():
    """Whether this host's contract module binds the admission in the dispatching context (4f198968)."""
    try:
        from agent import private_turn_admission as contract
    except ImportError:
        return False
    return hasattr(contract, '_BOUND')


@unittest.skipUnless(_binds_by_dispatch_context(), 'the 064c0c9d patch binds on the agent; this gap is closed from 4f198968')
class LateToolThreads(Fixture):
    """A tool thread can only ever act under the turn that dispatched it.

    Workers are started the way Hermes' executors start them: ``propagate_context_to_thread`` (a copy of the
    dispatching thread's context, taken at submit) on a real thread pool, and the call is *resolved inside the
    worker* (``resolve_invoke_tool_executor`` / ``_resolve_sequential_dispatch``), which is what
    ``_dispatch_worker`` and the terminal approval batch do. Only the pool and the gating events are the test's.
    """

    QUERY = {'query': 'paper'}
    NAME = 'palimpsest_cognition_evidence'

    def setUp(self):
        from concurrent.futures import ThreadPoolExecutor

        super().setUp()
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=8))
        self.go = threading.Event()

    def worker(self, agent, path='invoke', *, gate=True):
        """What one tool worker does: wait, resolve the call itself, run it. Returns the JSON result."""
        from agent.inline_tool_executors import resolve_invoke_tool_executor
        from agent.tool_executor import _ToolCallRef, _resolve_sequential_dispatch

        if gate:
            assert self.go.wait(60)
        if path == 'invoke':
            return json.loads(resolve_invoke_tool_executor(agent, self.NAME)(agent, dict(self.QUERY), None))
        ref = _ToolCallRef(self.NAME, dict(self.QUERY), 'task', 'call-1', [])
        return json.loads(_resolve_sequential_dispatch(agent, ref, []).execute(dict(self.QUERY)))

    def dispatch(self, agent, *paths, gate=True):
        from tools.context import propagate_context_to_thread

        return [self.pool.submit(propagate_context_to_thread(self.worker), agent, path, gate=gate)
                for path in paths]

    def test_a_worker_resolving_after_its_turn_ended_during_a_later_turn_is_refused(self):
        for path in ('invoke', 'sequential'):
            with self.subTest(path=path):
                self.calls.clear()
                self.go.clear()
                late = []
                self.turn(calls=(), before=lambda: late.extend(self.dispatch(self.agent, path)))
                self.assertEqual(len(late), 1)
                seen = []

                def during_the_later_turn():
                    seen.append(self.dispatch(self.agent, path, gate=False)[0].result(60))  # the later turn's own
                    self.calls.clear()  # only the late call's traffic is asserted below
                    self.go.set()
                    seen.append(late[0].result(60))

                outputs, admission = self.turn(calls=(), before=during_the_later_turn, reuse_agent=True)
                from agent import private_turn_admission as contract
                self.assertIs(type(admission), contract.PrivateTurnAdmission)  # the later turn really was admitted
                own, stale = seen
                self.assertEqual(own['status'], 'ok', own)  # the later turn is not collateral damage
                self.assertEqual([row['id'] for row in own.get('evidence', [])], [self.ident], own)
                self.assertMinimalSurfaceRefusal(stale)

    def test_a_late_worker_never_regains_a_turn_even_when_the_later_turn_is_still_running_its_own_tools(self):
        late = []
        self.turn(calls=(), before=lambda: late.extend(self.dispatch(self.agent, 'invoke', 'sequential')))
        results = []

        def later():
            own = self.dispatch(self.agent, 'invoke', 'sequential', 'invoke', gate=False)
            results.extend(f.result(60) for f in own)
            self.calls.clear()
            self.go.set()
            results.extend(f.result(60) for f in late)

        self.turn(calls=(), before=later, reuse_agent=True)
        self.assertEqual([r['status'] for r in results[:3]], ['ok'] * 3, results)
        for stale in results[3:]:
            self.assertRefused(stale, 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_a_late_worker_is_refused_when_no_turn_is_running_at_all(self):
        late = []
        self.turn(calls=(), before=lambda: late.extend(self.dispatch(self.agent, 'invoke', 'sequential')))
        self.go.set()
        for future in late:
            self.assertRefused(future.result(60), 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_a_thread_started_without_the_turns_context_has_no_admission(self):
        results = []

        def during():
            thread = threading.Thread(target=lambda: results.append(self.worker(self.agent, gate=False)))
            thread.start()
            thread.join(60)

        self.turn(calls=(), before=during)
        self.assertRefused(results[0], 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_concurrent_tool_batches_each_see_their_own_turn_only(self):
        from agent import private_turn_admission as contract

        batches = []

        def batch():
            admission = contract.of(self.agent)
            futures = self.dispatch(self.agent, 'invoke', 'sequential', 'invoke', 'sequential', gate=False)
            batches.append((admission, [f.result(60) for f in futures]))

        for _ in range(2):  # two turns, each with its own batch of four concurrent workers
            self.turn(calls=(), before=batch, reuse_agent=bool(batches))
        first, second = batches
        self.assertIsNot(first[0], second[0])  # a new turn, a new admission
        for _, results in batches:
            self.assertEqual([r['status'] for r in results], ['ok'] * 4, results)
        # And the same batch dispatched in turn one, resolving only once turn two runs, is refused.
        late, replies = [], []
        self.turn(calls=(), before=lambda: late.extend(self.dispatch(self.agent, 'invoke', 'sequential', 'invoke')),
                  reuse_agent=True)

        def later():
            self.go.set()
            replies.extend(f.result(60) for f in late)

        self.calls.clear()
        self.turn(calls=(), before=later, reuse_agent=True)
        self.assertEqual(len(replies), 3)
        for stale in replies:
            self.assertRefused(stale, 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_the_per_turn_call_limit_is_shared_by_a_concurrent_batch(self):
        results = []

        def batch():
            results.extend(f.result(60) for f in self.dispatch(self.agent, *(['invoke'] * 10), gate=False))

        self.turn(calls=(), before=batch)
        self.assertEqual(sorted(r['status'] for r in results), ['ok'] * 8 + ['unavailable'] * 2)

    def test_an_interrupted_turn_leaves_nothing_for_its_abandoned_workers_or_the_retry(self):
        late = []

        def interrupted():
            late.extend(self.dispatch(self.agent, 'invoke', 'sequential'))
            raise RuntimeError('the turn is cut short while its tool workers are still queued')

        outputs, admission = self.turn(calls=(), before=interrupted)
        self.assertIsNone(self.agent.__dict__.get('_private_turn_admission'))
        retried, stale = [], []

        def retry():
            retried.extend(f.result(60) for f in self.dispatch(self.agent, 'invoke', 'sequential', gate=False))
            self.calls.clear()
            self.go.set()
            stale.extend(f.result(60) for f in late)

        _, second = self.turn(calls=(), before=retry, reuse_agent=True)
        self.assertIsNot(second, admission)  # the retry is a new turn with a new admission
        self.assertEqual([r['status'] for r in retried], ['ok', 'ok'], retried)
        for result in stale:
            self.assertRefused(result, 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_a_call_retried_inside_one_turn_keeps_that_turns_admission(self):
        outputs, admission = self.turn(calls=(('palimpsest_cognition_evidence', {'query': 'paper'}),) * 2)
        self.assertEqual([o['status'] for o in outputs], ['ok', 'ok'])

    def test_a_subagent_object_and_its_workers_never_borrow_the_parents_turn(self):
        from agent import private_turn_admission as contract

        child = types.SimpleNamespace(_memory_manager=self.manager, _gateway_session_key='', _parent_agent=object(),
                                      _delegate_depth=1)
        seen = []

        def during():
            self.assertIs(type(contract.of(self.agent)), contract.PrivateTurnAdmission)
            seen.append(contract.of(child))
            seen.extend(f.result(60) for f in self.dispatch(child, 'invoke', 'sequential', gate=False))

        outputs, _ = self.turn(calls=(), before=during)
        self.assertIsNone(seen[0])
        for result in seen[1:]:
            self.assertRefused(result, 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_a_group_session_refuses_in_the_turn_and_in_its_workers(self):
        results = []
        outputs, admission = self.turn(
            calls=(), session={'_group': True},
            before=lambda: results.extend(f.result(60) for f in self.dispatch(self.agent, 'invoke', 'sequential',
                                                                                gate=False)))
        self.assertEqual(admission.reason, 'not_a_webapp_login')
        for result in results:
            self.assertRefused(result, 'unavailable', 'surface_unsupported')
        self.assertNoAuthorityTraffic()

    def test_nothing_is_stored_on_the_agent_and_a_forged_binding_is_ignored(self):
        from agent import private_turn_admission as contract

        agent = types.SimpleNamespace()
        contract._BOUND.set((agent, object()))
        self.addCleanup(contract._BOUND.set, None)
        self.assertIsNone(contract.of(agent))
        contract._BOUND.set(('not-the-agent', contract.UnsupportedTurn('x')))
        self.assertIsNone(contract.of(agent))
        contract._BOUND.set(None)

        def during():
            self.assertFalse([k for k in vars(self.agent) if 'admission' in k])

        self.turn(before=during)


class Grants(Fixture):
    def needs_grant(self):
        outputs, _ = self.turn()
        self.assertRefused(outputs[0], 'needs_configuration', 'owner_grant_required')
        self.assertNoAuthorityTraffic()

    def test_missing_wrong_actor_wrong_scope_and_unsafe_grants_are_refused(self):
        self.grant_path.unlink()
        self.needs_grant()
        for override in ({'user_id': 'someone-else'}, {'provider': 'nous'}, {'issuer': 'https://other.example.invalid'},
                         {'namespace': 'other'}, {'workspace': 'other'}, {'home': str(self.root)},
                         {'endpoint': 'http://127.0.0.1:1/mcp'}, {'generation': ''}, {'generation': 3}):
            with self.subTest(override=override):
                self.grant(**override)
                self.needs_grant()
        self.grant()
        self.grant_path.chmod(0o644)
        self.needs_grant()
        self.grant_path.chmod(0o600)
        self.grant_path.write_text(json.dumps({'provider': 'basic'}))
        self.needs_grant()

    def test_the_dashboard_grant_does_not_enable_chat(self):
        self.grant_path.rename(self.home / 'cognition-owner.json')
        self.needs_grant()


class Revocation(Fixture):
    def revoked(self, outputs):
        self.assertRefused(outputs[0], 'selection_unavailable')
        self.assertEqual(set(outputs[0]), {'status'})

    def test_browser_credential_rotation_before_the_call(self):
        from hermes_cli import browser_credential

        outputs, _ = self.turn(before=lambda: browser_credential.rotate('c' * 40))
        self.assertRefused(outputs[0], 'unavailable', 'selection_unavailable')
        self.assertNoAuthorityTraffic()

    def test_browser_credential_rotation_during_the_authority_read(self):
        from hermes_cli import browser_credential

        self.during['memory_select_retained_revision'] = lambda: browser_credential.rotate('d' * 40)
        outputs, _ = self.turn()
        self.revoked(outputs)

    def test_grant_regeneration_and_removal_during_the_read(self):
        self.during['memory_select_retained_revision'] = lambda: self.grant(generation='two')
        outputs, _ = self.turn()
        self.revoked(outputs)
        self.grant()
        self.during['memory_select_retained_revision'] = self.grant_path.unlink
        outputs, _ = self.turn()
        self.revoked(outputs)

    def test_socket_closed_or_session_replaced_during_the_read(self):
        transport = self.browser.socket()
        self.during['memory_select_retained_revision'] = lambda: setattr(transport, '_closed', True)
        outputs, _ = self.turn(transport)
        self.revoked(outputs)
        replaced = {}
        self.during['memory_select_retained_revision'] = lambda: self.server._sessions.pop('ui-sid', None)
        outputs, _ = self.turn()
        self.revoked(outputs)

    def test_identity_change_on_the_socket_during_the_read(self):
        transport = self.browser.socket()
        self.during['memory_select_retained_revision'] = lambda: setattr(
            transport, 'auth_identity', {**IDENTITY, 'user_id': 'swapped'})
        outputs, _ = self.turn(transport)
        self.revoked(outputs)

    def test_read_credential_rotation_during_the_read(self):
        token = self.home / 'reader'
        self.during['memory_select_retained_revision'] = lambda: token.write_text('s' * 32)
        outputs, _ = self.turn()
        self.revoked(outputs)

    def test_admission_does_not_outlive_its_turn(self):
        captured = []
        self.turn(before=lambda: None)
        # A tool call after the turn (no bound admission) is a refusal, not a replay.
        from agent.inline_tool_executors import resolve_invoke_tool_executor
        agent = types.SimpleNamespace(_memory_manager=self.manager, _gateway_session_key='')
        out = json.loads(resolve_invoke_tool_executor(agent, 'palimpsest_cognition_evidence')(
            agent, {'query': 'paper'}, None))
        self.assertRefused(out, 'unavailable', 'surface_unsupported')


class ManagedHost(Fixture):
    """A managed host whose Python cannot import the engine: evidence comes from the pinned runtime.

    The one-shot child is a real subprocess (``integrations.hermes.cli --private-read``) talking to a
    real loopback HTTP listener that serves the synthetic authority; the host process itself makes no
    authority request. The pinned runtime is a wrapper that reproduces what the installer pins.
    """

    def setUp(self):
        import shutil
        import uvicorn
        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        from starlette.middleware.base import BaseHTTPMiddleware

        super().setUp()
        self.served = []

        async def watch(request, call_next):
            name = json.loads(await request.body() or b'{}').get('params', {}).get('name')
            response = await call_next(request)
            self.served.append(name)
            if name in self.during:
                self.during.pop(name)()
            return response

        app = create_authority_app(self.store, AuthorityCredentials(READ, WRITE, 'desk'),
                                   enable_exact_revision_metadata=True)
        app.add_middleware(BaseHTTPMiddleware, dispatch=watch)
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0, log_level='critical'))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(setattr, server, 'should_exit', True)
        for _ in range(200):
            if server.started:
                break
            threading.Event().wait(0.05)
        self.assertTrue(server.started)
        endpoint = 'http://127.0.0.1:%d/mcp' % server.servers[0].sockets[0].getsockname()[1]
        config = self.home / 'plugins' / 'palimpsest' / 'authority.json'
        settings = json.loads(config.read_text())
        settings['endpoint'] = endpoint
        config.write_text(json.dumps(settings))
        self.endpoint = endpoint
        self.grant(endpoint=endpoint)
        # What the installer pins: a sibling cli.py bound to an absolute runtime that has the engine.
        managed = self.root / 'managed'
        managed.mkdir()
        runtime = managed / 'python'
        runtime.write_text('#!/bin/sh\nshift\nPYTHONPATH=%s exec %s -B "$@"\n'
                           % (os.pathsep.join(p for p in sys.path if p), sys.executable))
        runtime.chmod(0o700)
        from integrations.hermes import cli as source_cli
        cli = managed / 'cli.py'
        cli.write_bytes(Path(source_cli.__file__).read_bytes().replace(
            b'_RUNTIME = None  # pinned by the managed installer', ('_RUNTIME = %r' % str(runtime)).encode(), 1))
        cli.chmod(0o644)
        store = sys.modules['integrations.hermes.authority_store']
        self.enterContext(mock.patch.object(store, '__file__', str(managed / 'authority_store.py')))
        # The host's Python has no engine: the in-process bridge import refuses, the managed path takes over.
        self.enterContext(mock.patch.dict(sys.modules, {'palimpsest.cognition': None}))
        self.calls.clear()

    def test_the_pinned_runtime_returns_exact_evidence_and_the_host_reads_nothing_itself(self):
        outputs, _ = self.turn()
        result = outputs[0]
        self.assertEqual(result['status'], 'ok', result)
        self.assertEqual([e['id'] for e in result['evidence']], [self.ident])
        self.assertRegex(result['evidence'][0]['revision'], r'^[a-f0-9]{64}$')
        self.assertTrue(result['read_only'])
        self.assertIn('memory_select_retained_revision', self.served)
        self.assertNoAuthorityTraffic()

    def test_revocation_before_the_call_never_reaches_the_authority(self):
        from hermes_cli import browser_credential

        outputs, _ = self.turn(before=lambda: browser_credential.rotate('e' * 40))
        self.assertRefused(outputs[0], 'unavailable', 'selection_unavailable')
        self.assertEqual(self.served, [])

    def test_late_revocation_withholds_the_result(self):
        from hermes_cli import browser_credential

        token = self.home / 'reader'
        for revoke in (lambda: self.grant(generation='two', endpoint=self.endpoint),
                       self.grant_path.unlink,
                       lambda: browser_credential.rotate('f' * 40),
                       lambda: token.write_text('s' * 32)):
            with self.subTest(revoke=getattr(revoke, '__name__', 'step')):
                self.grant(endpoint=self.endpoint)
                token.write_text(READ)
                self.served.clear()
                self.during['memory_select_retained_revision'] = revoke
                outputs, _ = self.turn()
                self.assertIn('memory_select_retained_revision', self.served)
                self.assertRefused(outputs[0], 'selection_unavailable')
                self.assertEqual(set(outputs[0]), {'status'})

    def test_an_unpinned_runtime_refuses(self):
        store = sys.modules['integrations.hermes.authority_store']
        unpinned = self.root / 'unpinned'
        unpinned.mkdir()
        from integrations.hermes import cli as source_cli
        copy = unpinned / 'cli.py'
        copy.write_bytes(Path(source_cli.__file__).read_bytes())
        copy.chmod(0o644)
        with mock.patch.object(store, '__file__', str(unpinned / 'authority_store.py')):
            outputs, _ = self.turn()
        self.assertRefused(outputs[0], 'selection_unavailable')
        self.assertEqual(self.served, [])


class CaseInventoryGate(unittest.TestCase):
    def test_same_count_replacement_is_rejected(self):
        expected = ('case.alpha', 'case.beta', 'case.gamma')
        require_exact_case_ids(expected, expected)
        replacement = ('case.alpha', 'case.beta', 'case.replacement')
        self.assertEqual(len(replacement), len(expected))
        with self.assertRaisesRegex(AssertionError, 'inventory mismatch'):
            require_exact_case_ids(expected, replacement)
        with self.assertRaisesRegex(AssertionError, 'duplicate IDs'):
            require_exact_case_ids(expected, ('case.alpha', 'case.alpha', 'case.gamma'))


class ExactTurnFixture(Fixture):
    """Check status and evidence from the same turn against a separate exact reader."""

    owner_calls = (('palimpsest_cognition_status', {}),
                   ('palimpsest_cognition_evidence', {'query': 'paper'}))

    def setUp(self):
        super().setUp()
        from palimpsest.cognition import Authority

        # Take the expected witness through a separate exact-revision reader before the host turn.
        reader = Authority(ENDPOINT, 'demo', 'desk', READ, exact_bridge=True)
        _scope, rows, _times = reader.snapshot_times([self.ident])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['id'], self.ident)
        self.assertRegex(rows[0]['revision'], r'^[a-f0-9]{64}$')
        self.expected_witness = {key: rows[0][key] for key in ('id', 'revision', 'content')}
        self.calls.clear()

    def assertOwnerTurn(self, outputs):
        self.assertEqual(outputs, [{'state': 'available'}, {
            'status': 'ok', 'evidence': [self.expected_witness],
            'read_only': True, 'untrusted_data': True,
            'bounds': {'max_refs': 8, 'max_bytes': 4096},
        }])
        self.assertIn('memory_select_retained_revision', self.calls)
        self.assertLessEqual(set(self.calls), READS)

    def assertUnsupportedTurn(self, outputs):
        self.assertEqual(len(outputs), 2)
        self.assertEqual(outputs[0], {'state': 'unavailable', 'reason': 'surface_unsupported'})
        self.assertMinimalSurfaceRefusal(outputs[1])


class InstalledWheelLifecycle(ExactTurnFixture):
    """Focused acceptance case for an installed release's direct-turn evidence path."""

    def test_real_turn_returns_the_exact_independently_read_witness(self):
        outputs, _ = self.turn(calls=self.owner_calls)
        self.assertOwnerTurn(outputs)

        # Rotation makes the old tracked socket stale; the precise refusal must reveal no extra fields.
        from hermes_cli import browser_credential

        stale_socket = self.browser.socket()
        browser_credential.rotate('g' * 40)
        self.calls.clear()
        stale, _ = self.turn(stale_socket, calls=self.owner_calls)
        self.assertUnsupportedTurn(stale)

        # A new socket must make its own exact read, not reuse the earlier answer.
        self.calls.clear()
        reconnected, _ = self.turn(self.browser.socket(), calls=self.owner_calls)
        self.assertOwnerTurn(reconnected)

    def test_ordinary_prefetch_recall_still_returns_the_synthetic_record(self):
        recalled = self.provider.prefetch('paper label release version one', session_id='ordinary-recall')
        self.assertIn('Paper label release version one.', recalled)
        self.assertIn('memory_search_hybrid', self.calls)
        self.assertNotIn('palimpsest_cognition_evidence', self.calls)

        # The cognition-specific tool is disabled, but ordinary memory recall remains available.
        with mock.patch.dict(os.environ, {'PALIMPSEST_COGNITION': '0'}):
            self.assertNotIn('palimpsest_cognition_evidence',
                             [schema['name'] for schema in self.provider.get_tool_schemas()])
            self.calls.clear()
            recalled = self.provider.prefetch('paper label release version one', session_id='ordinary-disabled')
            self.assertIn('Paper label release version one.', recalled)
            self.assertIn('memory_search_hybrid', self.calls)
            self.assertNotIn('palimpsest_cognition_evidence', self.calls)

    def test_cross_profile_and_revoked_grant_withhold_exact_evidence(self):
        outputs, _ = self.turn(session={'profile_home': str(self.root / 'another-profile')})
        self.assertNotEqual(outputs[0].get('status'), 'ok', outputs[0])
        self.assertNotIn('evidence', outputs[0])
        self.assertNoAuthorityTraffic()

        self.during['memory_select_retained_revision'] = lambda: self.grant(generation='two')
        outputs, _ = self.turn()
        self.assertEqual(outputs[0], {'status': 'selection_unavailable'})
        self.assertIn('memory_select_retained_revision', self.calls)
        self.assertNotIn('evidence', outputs[0])

    def test_opt_out_removes_the_tool_without_authority_requests(self):
        with mock.patch.dict(os.environ, {'PALIMPSEST_COGNITION': '0'}):
            self.assertNotIn('palimpsest_cognition_evidence',
                             [schema['name'] for schema in self.provider.get_tool_schemas()])
            outputs, _ = self.turn()
            self.assertEqual(outputs[0], {'status': 'disabled'})
        self.assertNoAuthorityTraffic()


if __name__ == '__main__':
    unittest.main()
