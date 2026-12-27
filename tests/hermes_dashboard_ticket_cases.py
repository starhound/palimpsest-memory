# Appended to the relay acceptance module only on the pinned standalone-dashboard host.
@pytest.mark.asyncio
async def test_standalone_owner_ticket_requires_grant_and_live_provider(rig, monkeypatch):
    import hashlib
    import secrets
    from dataclasses import replace
    from plugins.dashboard_auth.basic import BasicAuthProvider, hash_password
    from hermes_cli import dashboard_auth, web_server_chat, web_server_session_relay
    from hermes_cli.dashboard_auth import routes
    from hermes_cli.private_dashboard_login import proof
    from hermes_cli.web_session_sockets import GATEWAY_SOCKET

    auth = BasicAuthProvider(username='owner-1', password_hash=hash_password('synthetic'),
                             secret=secrets.token_bytes(32))
    monkeypatch.setattr(dashboard_auth, 'get_provider', lambda name: auth if name == 'basic' else None)
    monkeypatch.setattr(routes, '_audit', lambda *a, **kw: None)
    session = auth.complete_password_login(username='owner-1', password='synthetic')
    current = auth.verify_session(access_token=session.access_token)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(auth_required=True)),
                          state=SimpleNamespace(session=current), client=None)
    grant = rig.home / 'cognition-chat.json'
    grant.write_text(json.dumps(dict(home=str(rig.home), provider='basic', issuer='', user_id='owner-1',
                                     generation='synthetic', namespace='demo', workspace='desk',
                                     endpoint='http://127.0.0.1:15301/mcp')))
    grant.chmod(0o600)
    key = 'HERMES_PRIVATE_DASHBOARD_GRANT'
    monkeypatch.delenv(key, raising=False)
    assert proof(req, current) is None
    monkeypatch.setenv(key, hashlib.sha256(grant.read_bytes()).hexdigest())
    for changes in (dict(user_id='wrong'), dict(provider='session-token'), dict(access_token='invalid')):
        req.state.session = replace(current, **changes)
        assert proof(req, req.state.session) is None
    req.state.session = current
    req.app.state.ui_surface = 'webapp'
    assert proof(req, current) is None
    del req.app.state.ui_surface
    assert proof(req, current) is not None
    ticket = (await routes.api_auth_ws_ticket(req))['ticket']
    client = _Client()
    client.query_params, client.headers, client.scope = {'ticket': ticket}, {}, {}
    assert web_server_chat._consume_ws_ticket(client, lambda *_: None, GATEWAY_SOCKET, auth_required=True)[0] is None
    task = asyncio.create_task(web_server_session_relay.SessionRelay(rig.home).relay(
        client, client._hermes_auth_identity, None))
    try:
        for _ in range(200):
            if rig.sockets or task.done():
                break
            await asyncio.sleep(0.01)
        assert rig.sockets
        connection = SimpleNamespace(client=client, task=task, gateway=rig.sockets[-1])
        admission, _ = _admit(rig, connection)
        assert _private(admission) and admission.current()
        assert session.access_token not in repr(connection.gateway.identity)
        auth.revoke_access_session(access_token=session.access_token)
        from hermes_cli.relayed_login import revoke_ended_dashboard_logins
        await asyncio.to_thread(revoke_ended_dashboard_logins)
        assert not admission.current()
        assert not _private(_admit(rig, connection)[0])
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

@pytest.mark.asyncio
async def test_default_tab_uses_only_the_serving_authority_for_a_current_browser_ticket(rig, monkeypatch):
    from hermes_cli import mcp_startup, web_server_chat
    from hermes_cli.web_routers import chat_ws, webapp
    from hermes_cli.web_session_sockets import GATEWAY_SOCKET
    from tui_gateway.ws import WSTransport

    client = _Client()
    client.app = SimpleNamespace(state=SimpleNamespace(session_authority=rig.authority))
    client.scope, client.headers = {}, {}
    client.query_params = {'ticket': webapp.mint_socket_ticket(
        LOGIN, GATEWAY_SOCKET, sign_in=rig.browser_credential.generation())}
    assert web_server_chat._consume_ws_ticket(client, lambda *_: None, GATEWAY_SOCKET, auth_required=True)[0] is None
    captured = []

    async def capture(ws, **kwargs):
        captured.append(WSTransport(ws, asyncio.get_running_loop(), auth_identity=kwargs['auth_identity']))

    monkeypatch.setattr(mcp_startup, 'start_deferred_mcp_discovery_now', lambda: None)
    monkeypatch.setattr('tui_gateway.ws.handle_ws', capture)
    await chat_ws._gateway_ws_in_process(client)
    transport, = captured
    assert transport.auth_identity['profile_id'] == rig.authority.profile_id
    assert transport.auth_identity['instance_id'] == rig.authority.instance_id
    connection = SimpleNamespace(gateway=SimpleNamespace(transport=transport))
    admission, _ = _admit(rig, connection)
    assert _private(admission) and admission.current()
    await asyncio.to_thread(rig.browser_credential.rotate, 'replacement')
    assert not admission.current()
