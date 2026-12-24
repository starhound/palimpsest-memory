"""Private Webapp turn admission for a chat the standalone dashboard relays to the gateway.

REAL here: the dashboard's relay (``SessionRelay.relay`` with its lease keeper and mint), the browser
credential and its rotation (``browser_credential.rotate``, socket tracking), the control socket's request
handler with the real ``relayed-login-*`` verbs and ``TicketStore``, the gateway's own ``/api/ws`` ticket
redemption (``GatewayRuntimeAPI``), ``WSTransport`` and the host's ``admit_turn``.
SYNTHETIC: the network hops (the control socket's unix transport, the gateway websocket), the browser's
socket object, the identity provider and the agent.
"""
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

import gateway.session_managed_worker  # noqa: F401  (import-time update recovery before the home I/O guard)
from persistence_assembly import close_stores_under

LOGIN = {'user_id': 'owner-1', 'provider': 'basic', 'issuer': 'https://issuer.example.invalid'}


class _Client:
    """The dashboard client's socket as the relay sees it."""
    query_params: dict = {}

    def __init__(self):
        self.closed, self.sent = [], []

    async def accept(self, subprotocol=None):
        pass

    async def receive(self):
        await asyncio.Event().wait()

    async def send_text(self, text):
        self.sent.append(text)

    async def send_bytes(self, data):
        self.sent.append(data)

    async def close(self, code=1000, reason=''):
        self.closed.append(code)


class _GatewaySocket:
    """The dashboard's end of the gateway socket; closing it releases the gateway's handler."""
    subprotocol = 'hermes-gateway-v1'
    close_code, close_reason = None, ''

    def __init__(self, release):
        self.release, self.ended = release, asyncio.Event()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.ended.wait()
        raise StopAsyncIteration

    async def send(self, data):
        pass

    async def close(self, code=1000, reason=''):
        self.close_code = code
        self.ended.set()
        self.release.set()


class _Rig(SimpleNamespace):
    pass


@pytest_asyncio.fixture
async def rig(monkeypatch):
    from gateway import relayed_login, run
    from gateway.config import GatewayConfig
    from gateway.control_socket import GatewayControlServer
    from gateway.owner_identity import host_owner_subject
    from gateway.run_api import GatewayRuntimeAPI
    from gateway.runtime_bootstrap import TicketStore
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from hermes_cli import browser_credential, gateway_client, gateway_runtime
    from hermes_cli import web_server as web
    from hermes_cli import web_server_chat
    from hermes_cli import web_server_session_relay as relay_mod
    from hermes_constants import get_hermes_home
    from tui_gateway.ws import WSTransport

    clock = SimpleNamespace(now=1000.0)
    registry = relayed_login.RelayedLogins(clock=lambda: clock.now)
    monkeypatch.setattr(relayed_login, 'REGISTRY', registry)
    monkeypatch.setattr(web, '_SESSION_TOKEN', 'browser-credential-one')  # restored after the test
    home = Path(get_hermes_home()).resolve()
    monkeypatch.setattr(run, '_load_gateway_config', lambda *path: {'platform_toolsets': {'cli': []}})
    store = SessionStore(home / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _running=True, session_runtime_descriptor={'state': 'ready'},
                             _cached_agent_for=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id='fixture')
    runner.session_authority = authority
    runner.session_ticket_store = TicketStore('fixture', frozenset({str(home)}))
    control = GatewayControlServer(home)
    control.ticket_store = runner.session_ticket_store
    control.private_handlers.update(relayed_login.control_handlers(lambda: control.ticket_store, registry))
    owner = host_owner_subject()
    endpoint = gateway_runtime.GatewayEndpoint(str(home), 'fixture', 1, 1, 'http://127.0.0.1:1', 'none', frozenset())
    monkeypatch.setattr(relay_mod, '_resolve_gateway',
                        lambda home, *a, **k: gateway_runtime.GatewayDiscovery('ready', endpoint))
    calls, secrets_seen = [], []

    def control_query(_home, request, timeout=5):
        calls.append(json.loads(request)['verb'])  # the same-OS-user peer gate is the owner's uid
        answer = control.handle_request_line(request, owner)
        result = json.loads(answer).get('result') or {}
        secrets_seen.extend(v for k, v in result.items() if k in {'ticket', 'lease'})
        return answer
    monkeypatch.setattr(gateway_client, 'private_control_query', control_query)

    sockets = []  # one per gateway socket: the gateway-side WSTransport the host would hold

    async def handle(ws, **kwargs):
        loop = asyncio.get_running_loop()
        released = asyncio.Event()
        transport = WSTransport(SimpleNamespace(), loop, auth_identity=kwargs['auth_identity'])
        sockets.append(SimpleNamespace(transport=transport, identity=kwargs['auth_identity'], released=released))
        await released.wait()
        transport._closed = True

    monkeypatch.setattr('tui_gateway.ws.handle_ws', handle)
    monkeypatch.setattr(web, '_DASHBOARD_EMBEDDED_CHAT_ENABLED', True)
    monkeypatch.setattr(web_server_chat, '_ws_request_is_allowed', lambda ws: True)

    async def fallback(*args):
        pytest.fail('a ticketed native socket must not enter the legacy fallback')
    api = GatewayRuntimeAPI(fallback, runner, web.app)
    tasks = []

    async def dial(url, *, subprotocols, **_):
        state = []

        async def receive():
            if not state:
                state.append(1)
                return {'type': 'websocket.connect'}
            await asyncio.Event().wait()

        async def send(message):
            pass
        scope = {'type': 'websocket', 'path': '/api/ws', 'scheme': 'ws', 'query_string': b'',
                 'client': ('127.0.0.1', 1234), 'server': ('127.0.0.1', 1),
                 'headers': [(b'sec-websocket-protocol', ', '.join(subprotocols).encode())],
                 'subprotocols': subprotocols}
        before = len(sockets)
        task = asyncio.create_task(api(scope, receive, send))
        tasks.append(task)
        for _ in range(200):
            if len(sockets) > before or task.done():
                break
            await asyncio.sleep(0.01)
        assert len(sockets) > before, 'the gateway refused the relayed socket'
        return _GatewaySocket(sockets[-1].released)
    monkeypatch.setattr('websockets.asyncio.client.connect', dial)
    monkeypatch.setattr('hermes_cli.relayed_login.RENEW_INTERVAL_S', 0.05)
    yield _Rig(secrets=secrets_seen, home=home, owner=owner, registry=registry, clock=clock, calls=calls, sockets=sockets,
               control=control, runner=runner, authority=authority, browser_credential=browser_credential)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    close_stores_under(authority.persistence.scope.profile_dir)


async def _connect(rig, identity=LOGIN, *, tracked=True):
    """One dashboard client signed in with *identity* and relayed to the gateway; returns its handles."""
    from hermes_cli import web_session_sockets
    from hermes_cli import web_server_session_relay as relay_mod
    client = _Client()
    if tracked:
        web_session_sockets.track(client, rig.browser_credential.generation())
    before = len(rig.sockets)
    task = asyncio.create_task(relay_mod.SessionRelay(rig.home).relay(client, identity, None))
    for _ in range(300):
        if len(rig.sockets) > before:
            break
        await asyncio.sleep(0.01)
    assert len(rig.sockets) > before, 'the relay never reached the gateway'
    await asyncio.sleep(0.2)  # the lease keeper's first renewals
    return SimpleNamespace(client=client, task=task, gateway=rig.sockets[-1])


def _admit(rig, connection, **overrides):
    """The host's classification of a prompt turn on the connection's gateway socket."""
    from tui_gateway.private_turn_admission import admit_turn
    agent = SimpleNamespace(_parent_agent=None, _delegate_depth=0)
    session = {'transport': connection.gateway.transport, 'session_key': 'k1', 'profile_home': str(rig.home),
               'agent': agent, **overrides}
    sessions = {'s1': session}
    admission = admit_turn('s1', session, agent, turn_author=None, display_kind=None,
                           registered=lambda: sessions.get('s1') is session)
    return admission, sessions


async def _end(connection):
    connection.gateway.released.set()
    connection.task.cancel()
    await asyncio.gather(connection.task, return_exceptions=True)


def _private(admission):
    from agent.private_turn_admission import PrivateTurnAdmission
    return isinstance(admission, PrivateTurnAdmission)


@pytest.mark.asyncio
async def test_a_verified_relayed_login_is_admitted_with_its_own_provider_issuer_user_and_profile(rig, caplog):
    caplog.set_level(logging.DEBUG)
    connection = await _connect(rig)
    try:
        identity = connection.gateway.identity
        assert identity['relayed_login'] is True and identity['provider'] == 'local'
        admission, _ = _admit(rig, connection)
        assert _private(admission), admission
        assert (admission.provider, admission.issuer, admission.user_id) == (
            LOGIN['provider'], LOGIN['issuer'], LOGIN['user_id'])
        assert admission.profile_home == str(rig.home) and admission.current() is True
        # The turn's identity is the dashboard's verified login, not the native ticket's subject.
        assert admission.user_id != identity['user_id']
        assert rig.calls[:1] == ['relayed-login-mint'] and 'relayed-login-renew' in rig.calls
        # No reusable credential reaches the socket identity, the client, a repr or a log.
        assert len(rig.secrets) == 2  # the ticket and the lease, seen only on the control channel
        blob = json.dumps(identity, default=str) + repr(admission) + ''.join(map(str, connection.client.sent)) + caplog.text
        assert not any(secret in blob for secret in rig.secrets) and 'hermes-gateway-ticket.' not in blob
        assert connection.client.sent == [] and connection.client.closed == []
    finally:
        await _end(connection)


@pytest.mark.asyncio
async def test_late_revocation_ends_the_admission_at_once_and_a_new_turn_is_refused(rig):
    connection = await _connect(rig)
    try:
        admission, sessions = _admit(rig, connection)
        assert admission.current() is True
        await asyncio.to_thread(rig.browser_credential.rotate, 'browser-credential-two')  # hermes webapp --sign-out
        assert admission.current() is False  # revoked by push: no waiting for a lease to lapse
        again, _ = _admit(rig, connection)
        assert not _private(again) and again.reason == 'relayed_login_unverifiable'
        for _ in range(100):
            if 4401 in connection.client.closed:
                break
            await asyncio.sleep(0.01)
        assert 4401 in connection.client.closed  # the browser's socket ended with its sign-in
    finally:
        await _end(connection)


@pytest.mark.asyncio
async def test_a_dashboard_that_stops_renewing_loses_the_admission_after_the_lease(rig, monkeypatch):
    from gateway.relayed_login import LEASE_TTL_S
    from hermes_cli.relayed_login import Lease
    connection = await _connect(rig)
    try:
        admission, _ = _admit(rig, connection)
        assert admission.current() is True
        # The dashboard process dies: no renewal and no revoke ever arrives.
        monkeypatch.setattr(Lease, 'renew', lambda self: 'ok')
        monkeypatch.setattr(Lease, 'revoke', lambda self: None)
        await asyncio.sleep(0.2)
        rig.clock.now += LEASE_TTL_S + 1
        assert admission.current() is False
    finally:
        await _end(connection)


@pytest.mark.asyncio
async def test_the_lease_outlives_a_slow_renewal_but_not_a_missing_one(rig):
    from gateway.relayed_login import LEASE_TTL_S
    connection = await _connect(rig)
    try:
        admission, _ = _admit(rig, connection)
        rig.clock.now += LEASE_TTL_S - 1
        await asyncio.sleep(0.3)  # the dashboard renews
        rig.clock.now += LEASE_TTL_S - 1
        assert admission.current() is True
    finally:
        await _end(connection)


@pytest.mark.asyncio
async def test_disconnect_and_reconnect_never_revive_an_earlier_admission(rig):
    first = await _connect(rig)
    admission, _ = _admit(rig, first)
    assert admission.current() is True
    await _end(first)  # the browser's socket ends: lease revoked, handler released
    for _ in range(100):
        if not admission.current():
            break
        await asyncio.sleep(0.01)
    assert admission.current() is False
    second = await _connect(rig)
    try:
        assert second.gateway.identity['relay_login_ref'] != first.gateway.identity['relay_login_ref']
        fresh, _ = _admit(rig, second)
        assert _private(fresh) and fresh.current() is True
        assert admission.current() is False  # the old turn stays dead; reconnecting does not reuse it
        # A turn still bound to the first socket's transport cannot be re-admitted either.
        stale, _ = _admit(rig, first)
        assert not _private(stale)
    finally:
        await _end(second)


@pytest.mark.asyncio
async def test_egress_after_the_socket_closes_is_refused(rig):
    connection = await _connect(rig)
    try:
        admission, _ = _admit(rig, connection)
        assert admission.current() is True
        connection.gateway.transport._closed = True  # the gateway's socket to the dashboard went away
        assert admission.current() is False
    finally:
        await _end(connection)


@pytest.mark.asyncio
async def test_a_session_that_was_replaced_or_closed_ends_the_admission(rig):
    connection = await _connect(rig)
    try:
        admission, sessions = _admit(rig, connection)
        sessions['s1']['_closing'] = True
        assert admission.current() is False
        again, sessions = _admit(rig, connection)
        sessions.pop('s1')
        assert again.current() is False
    finally:
        await _end(connection)


@pytest.mark.parametrize('override,reason', [
    ({'_group': True}, 'not_a_webapp_login'),
    ({'profile_home': '/somewhere/else'}, 'relayed_profile_mismatch'),
    ({'source': 'hosted-room'}, None),
])
@pytest.mark.asyncio
async def test_groups_and_other_profiles_are_refused(rig, override, reason):
    connection = await _connect(rig)
    try:
        admission, _ = _admit(rig, connection, **override)
        if reason is None:
            from tui_gateway.hosted_room_driver import ROOM_SESSION_SOURCE
            admission, _ = _admit(rig, connection, source=ROOM_SESSION_SOURCE)
            reason = 'shared_room'
        assert not _private(admission) and admission.reason == reason
    finally:
        await _end(connection)


@pytest.mark.asyncio
async def test_a_login_that_is_not_the_owner_is_relayed_as_before_but_never_admitted(rig):
    connection = await _connect(rig, {'user_id': 'stranger', 'provider': 'unknown-idp', 'issuer': 'x'})
    try:
        assert connection.gateway.identity['relayed_login'] is True  # the chat itself still works
        assert 'relay_login_ref' not in connection.gateway.identity
        admission, _ = _admit(rig, connection)
        assert not _private(admission) and admission.reason == 'relayed_login_unverifiable'
        assert rig.registry.verified('anything') is None
    finally:
        await _end(connection)


@pytest.mark.parametrize('identity', [
    {'user_id': 'OWNER', 'provider': 'local'},  # native bootstrap presented to the dashboard
    {'user_id': 'server-internal', 'provider': 'server-internal'},  # the embedded TUI child
])
@pytest.mark.asyncio
async def test_native_and_internal_sockets_carry_no_login(rig, identity):
    identity = {**identity, 'user_id': rig.owner if identity['user_id'] == 'OWNER' else identity['user_id']}
    connection = await _connect(rig, identity)
    try:
        assert 'relay_login_ref' not in connection.gateway.identity
        admission, _ = _admit(rig, connection)
        assert not _private(admission)
    finally:
        await _end(connection)


@pytest.mark.asyncio
async def test_a_socket_the_browser_credential_did_not_admit_carries_no_login(rig):
    connection = await _connect(rig, tracked=False)  # no ``web_session_sockets.track``: nothing to revoke on sign-out
    try:
        assert 'relay_login_ref' not in connection.gateway.identity
        assert rig.calls.count('relayed-login-mint') == 0
        admission, _ = _admit(rig, connection)
        assert not _private(admission) and admission.reason == 'relayed_login_unverifiable'
    finally:
        await _end(connection)


@pytest.mark.asyncio
async def test_a_credential_that_was_replaced_before_the_dial_carries_no_login(rig):
    from hermes_cli import web_session_sockets
    from hermes_cli import web_server_session_relay as relay_mod
    client = _Client()
    web_session_sockets.track(client, rig.browser_credential.generation())
    rig.browser_credential.rotate('browser-credential-two')  # closes it, forgets its record
    task = asyncio.create_task(relay_mod.SessionRelay(rig.home).relay(client, LOGIN, None))
    await asyncio.sleep(0.3)
    assert rig.calls.count('relayed-login-mint') == 0
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_forged_or_stale_references_on_a_native_identity_are_never_a_login(rig):
    from gateway.relayed_login import verified_login
    connection = await _connect(rig)
    try:
        good = dict(connection.gateway.identity)
        assert verified_login(good) is not None
        for forged in ({**good, 'relay_login_ref': '1' * 32}, {**good, 'user_id': 'someone-else'},
                       {**good, 'profile_id': '/other'}, {**good, 'instance_id': 'other'},
                       {**good, 'relayed_login': False}, {**good, 'native_bootstrap': False},
                       {**good, 'provider': 'basic'}, {**good, 'relay_login_ref': ['x']},
                       {k: v for k, v in good.items() if k != 'relay_login_ref'}):
            assert verified_login(forged) is None, forged
        rig.registry.clear()
        assert verified_login(good) is None
    finally:
        await _end(connection)


@pytest.mark.asyncio
async def test_a_gateway_that_does_not_know_the_verbs_still_serves_the_chat_unverified(rig, monkeypatch):
    from hermes_cli import gateway_client
    real = gateway_client.private_control_query

    def older(home, request, timeout=5):
        if json.loads(request)['verb'].startswith('relayed-login-'):
            return json.dumps({'ok': False, 'error': 'unknown verb', 'protocol': 1, 'id': 1}).encode() + b'\n'
        return real(home, request, timeout)
    monkeypatch.setattr(gateway_client, 'private_control_query', older)
    connection = await _connect(rig)
    try:
        assert connection.gateway.identity['relayed_login'] is True
        assert 'relay_login_ref' not in connection.gateway.identity
        admission, _ = _admit(rig, connection)
        assert not _private(admission) and admission.reason == 'relayed_login_unverifiable'
    finally:
        await _end(connection)


def test_the_control_verbs_refuse_everything_but_the_exact_owner_envelope(rig_sync):
    control = rig_sync.control
    owner = rig_sync.owner

    def call(verb, params, peer=owner, **envelope):
        request = {'protocol': 1, 'id': 1, 'verb': verb, 'params': params, **envelope}
        return json.loads(control.handle_request_line(json.dumps(request).encode(), peer))
    base = {'profile_id': str(rig_sync.home), 'instance_id': 'fixture',
            'login': {'provider': 'basic', 'issuer': '', 'user_id': 'u'}}
    assert call('relayed-login-mint', base)['ok'] is True
    refused = [call('relayed-login-mint', base, peer=None), call('relayed-login-mint', base, peer='uid:0'),
               call('relayed-login-mint', {**base, 'subject': 'x'}),
               call('relayed-login-mint', {**base, 'instance_id': 'old'}),
               call('relayed-login-mint', {**base, 'profile_id': '/not/served'}),
               call('relayed-login-mint', {**base, 'login': {**base['login'], 'provider': 'unknown-idp'}}),
               call('relayed-login-mint', {**base, 'login': {**base['login'], 'provider': 'local'}}),
               call('relayed-login-mint', {**base, 'login': {**base['login'], 'user_id': ' '}}),
               call('relayed-login-mint', {**base, 'login': {**base['login'], 'extra': 1}}),
               call('relayed-login-mint', base, extra='x'),
               call('relayed-login-renew', {'lease': 'nope'}), call('relayed-login-revoke', {'lease': 'nope'}),
               call('relayed-login-renew', {'lease': 'nope', 'x': 1})]
    assert [r['ok'] for r in refused[:10]] == [False] * 10
    assert refused[10]['result'] == {'renewed': False} and refused[11]['result'] == {'revoked': False}
    assert refused[12]['ok'] is False


def test_a_relay_reference_needs_the_dashboard_mark(rig_sync):
    from gateway.runtime_bootstrap import DASHBOARD_LOGIN
    store = rig_sync.runner.session_ticket_store
    for bad in ({'relay_ref': 'r'}, {'via': DASHBOARD_LOGIN, 'relay_ref': ''}, {'via': DASHBOARD_LOGIN, 'relay_ref': 7}):
        with pytest.raises(PermissionError):
            store.mint(profile_id=str(rig_sync.home), subject='uid:1', purpose='interactive', **bad)
    ticket = store.mint(profile_id=str(rig_sync.home), subject='uid:1', purpose='interactive',
                        via=DASHBOARD_LOGIN, relay_ref='r' * 32)
    assert store.redeem(ticket, profile_id=None, purpose='interactive')['relay_ref'] == 'r' * 32


@pytest.fixture
def rig_sync(tmp_path_factory):
    from gateway import relayed_login
    from gateway.control_socket import GatewayControlServer
    from gateway.owner_identity import host_owner_subject
    from gateway.runtime_bootstrap import TicketStore
    home = tmp_path_factory.mktemp('relay-verbs')
    registry = relayed_login.RelayedLogins()
    control = GatewayControlServer(home)
    control.ticket_store = TicketStore('fixture', frozenset({str(home)}))
    control.private_handlers.update(relayed_login.control_handlers(lambda: control.ticket_store, registry))
    return SimpleNamespace(control=control, registry=registry, owner=host_owner_subject(), home=home,
                           runner=SimpleNamespace(session_ticket_store=control.ticket_store))
