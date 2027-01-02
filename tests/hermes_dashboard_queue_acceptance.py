"""Synthetic owner, real Basic session, ticket, gateway FIFO and provider dispatch."""

import asyncio

import hermes_bootstrap  # noqa: F401
import pytest

from tests import hermes_admission_acceptance as base
from tests import hermes_relay_acceptance as relay


class SessionRelayEvidence(base.ExactTurnFixture):
    """Dispatch real owner turns on the older pin's session relay, without a FIFO."""

    def test_owner_reconnect_and_revocation(self):
        asyncio.run(self.chat())

    async def chat(self):
        async def dispatch(connection, *, allowed, path="invoke"):
            self.calls.clear()
            outputs, _ = await asyncio.to_thread(
                self.turn,
                connection.gateway.transport,
                calls=self.owner_calls,
                session={"profile_home": str(self.home)},
                path=path,
            )
            if allowed:
                self.assertOwnerTurn(outputs)
            else:
                self.assertUnsupportedTurn(outputs)

        with pytest.MonkeyPatch.context() as patch:
            gen = relay.rig.__wrapped__(patch)
            rig = await anext(gen)
            try:
                self.assertEqual(rig.home, self.home)
                first = await relay._connect(rig)
                try:
                    first_ref = first.gateway.identity["relay_login_ref"]
                    await dispatch(first, allowed=True)
                finally:
                    await relay._end(first)
                second = await relay._connect(rig)
                try:
                    self.assertNotEqual(
                        first_ref, second.gateway.identity["relay_login_ref"]
                    )
                    self.assertIsNone(rig.registry.verified(first_ref))
                    await dispatch(first, allowed=False)
                    await dispatch(second, allowed=True, path="sequential")
                    await asyncio.to_thread(
                        rig.browser_credential.rotate, "browser-credential-two"
                    )
                    await dispatch(second, allowed=False, path="sequential")
                finally:
                    await relay._end(second)
            finally:
                await gen.aclose()


class DashboardQueueAcceptance(base.ExactTurnFixture):
    def test_ticket_to_queued_evidence_and_logout(self):
        asyncio.run(self.chat())

    async def chat(self):
        with pytest.MonkeyPatch.context() as patch:
            gen = relay.rig.__wrapped__(patch)
            rig = await anext(gen)
            self.assertEqual(rig.home, self.home)
            try:
                import hashlib
                import secrets
                from types import SimpleNamespace as N

                from hermes_cli import (
                    dashboard_auth,
                    web_server_chat,
                )
                from hermes_cli import (
                    web_server_session_relay as mod,
                )
                from hermes_cli.dashboard_auth import routes
                from hermes_cli.web_session_sockets import GATEWAY_SOCKET
                from plugins.dashboard_auth.basic import (
                    BasicAuthProvider,
                    hash_password,
                )

                auth = BasicAuthProvider(
                    username="owner-1",
                    password_hash=hash_password("synthetic"),
                    secret=secrets.token_bytes(32),
                )
                patch.setattr(
                    dashboard_auth,
                    "get_provider",
                    lambda name: auth if name == "basic" else None,
                )
                session = auth.complete_password_login(
                    username="owner-1", password="synthetic"
                )
                self.grant(issuer="")
                patch.setenv(
                    "HERMES_PRIVATE_DASHBOARD_GRANT",
                    hashlib.sha256(self.grant_path.read_bytes()).hexdigest(),
                )
                req = N(
                    app=N(state=N(auth_required=True)),
                    state=N(
                        session=auth.verify_session(access_token=session.access_token)
                    ),
                    client=None,
                )
                patch.setattr(routes, "_audit", lambda *a, **kw: None)
                from dataclasses import replace

                from hermes_cli.private_dashboard_login import proof

                assert proof(req, replace(req.state.session, user_id="wrong")) is None
                assert (
                    proof(req, replace(req.state.session, provider="session-token"))
                    is None
                )
                assert (
                    proof(req, replace(req.state.session, access_token="invalid"))
                    is None
                )
                req.app.state.ui_surface = "webapp"
                assert proof(req, req.state.session) is None
                del req.app.state.ui_surface
                with pytest.MonkeyPatch.context() as absent:
                    absent.delenv("HERMES_PRIVATE_DASHBOARD_GRANT")
                    assert proof(req, req.state.session) is None

                async def connect():
                    ticket = (await routes.api_auth_ws_ticket(req))["ticket"]
                    ws = relay._Client()
                    ws.query_params = {"ticket": ticket}
                    ws.headers = {}
                    ws.scope = {}
                    self.assertIsNone(
                        web_server_chat._consume_ws_ticket(
                            ws, lambda *_: None, GATEWAY_SOCKET, auth_required=True
                        )[0]
                    )
                    before = len(rig.sockets)
                    task = asyncio.create_task(
                        mod.SessionRelay(rig.home).relay(
                            ws, ws._hermes_auth_identity, None
                        )
                    )
                    try:
                        for _ in range(200):
                            if task.done():
                                task.result()
                                self.fail(
                                    "relay exited before a fresh ticket was redeemed"
                                )
                            if len(rig.sockets) > before:
                                break
                            await asyncio.sleep(0.01)
                        self.assertEqual(len(rig.sockets), before + 1)
                        return N(client=ws, task=task, gateway=rig.sockets[-1])
                    except BaseException:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        raise

                async def relayed_turn(connection, *, refused=False):
                    self.calls.clear()
                    outputs, _ = await asyncio.to_thread(
                        self.turn,
                        connection.gateway.transport,
                        calls=self.owner_calls,
                        session={"profile_home": str(self.home)},
                    )
                    if refused:
                        self.assertUnsupportedTurn(outputs)
                    else:
                        self.assertOwnerTurn(outputs)

                async def require_revoked(connection):
                    lease = connection.gateway.identity["relay_login_ref"]
                    for _ in range(200):
                        if rig.registry.verified(lease) is None:
                            return
                        await asyncio.sleep(0.01)
                    self.fail("old relay lease remained current")

                c = await connect()
                try:
                    calls = self.owner_calls
                    await relayed_turn(c)
                    import json
                    from types import SimpleNamespace as NS

                    from agent.inline_tool_executors import resolve_invoke_tool_executor
                    from agent.tool_executor import (
                        _resolve_sequential_dispatch,
                        _ToolCallRef,
                    )
                    from gateway.run_turn_runner import TurnRunner
                    from gateway.session_controls import AuthorityConnection
                    from gateway.session_local import create_local_session
                    from gateway.turn_context import TurnContext

                    async def send(*args):
                        pass

                    t = c.gateway.transport
                    t._ws.send_text = send
                    conn = AuthorityConnection(
                        rig.authority, t, t.auth_identity, operator=True
                    )
                    ref = create_local_session(
                        rig.authority,
                        conn.actor,
                        dict(
                            request_id="create",
                            source="cli",
                            cwd=str(self.home),
                            model="m",
                            toolsets=[],
                        ),
                    )
                    await conn.dispatch(
                        {
                            "id": 1,
                            "method": "session.resume",
                            "params": {"session_id": ref.session_id},
                        }
                    )
                    results = []
                    errors = []

                    async def handle(event):
                        try:
                            tr = TurnRunner.__new__(TurnRunner)
                            tr._ctx = TurnContext(
                                source=event.source,
                                session_key="fake",
                                session_id=ref.session_id,
                                inbound_message_id=event.message_id,
                                message=event.text,
                            )
                            tr._runner = rig.runner
                            tr._opening_prelude = lambda *x: None
                            tr._native_image_run_message = lambda: event.text

                            def converse(*args, **kw):
                                out = []
                                for name, params in calls:
                                    if path == "sequential":
                                        value = _resolve_sequential_dispatch(
                                            agent,
                                            _ToolCallRef(
                                                name, dict(params), "task", "call-1", []
                                            ),
                                            [],
                                        ).execute(dict(params))
                                    else:
                                        value = resolve_invoke_tool_executor(
                                            agent, name
                                        )(agent, dict(params), None)
                                    out.append(json.loads(value))
                                results.append(out)
                                return {"final_response": "ok", "messages": []}

                            agent = NS(
                                session_id=ref.session_id,
                                _gateway_session_key="",
                                _memory_manager=self.manager,
                                run_conversation=converse,
                                _should_emit_quiet_tool_messages=lambda *a, **k: False,
                            )
                            await asyncio.to_thread(
                                tr._run_conversation_with_approval,
                                agent,
                                [],
                                None,
                                None,
                                None,
                            )
                        except BaseException as e:
                            errors.append(e)
                            raise
                        return "ok"

                    rig.runner._handle_message = handle
                    for path in ("invoke", "sequential", "reconnected", "revoked"):
                        if path == "reconnected":
                            await conn.close()
                            previous = c
                            await relay._end(previous)
                            await require_revoked(previous)
                            c = await connect()
                            self.assertNotEqual(
                                c.gateway.identity["relay_login_ref"],
                                previous.gateway.identity["relay_login_ref"],
                            )
                            await relayed_turn(previous, refused=True)
                            await relayed_turn(c)
                            t = c.gateway.transport
                            t._ws.send_text = send
                            conn = AuthorityConnection(
                                rig.authority, t, t.auth_identity, operator=True
                            )
                            await conn.dispatch(
                                {
                                    "id": 2,
                                    "method": "session.resume",
                                    "params": {"session_id": ref.session_id},
                                }
                            )
                        if path == "revoked":
                            auth.revoke_access_session(
                                access_token=session.access_token
                            )
                            await require_revoked(c)
                            await relayed_turn(c, refused=True)
                        self.calls.clear()
                        await conn.submit(
                            ref,
                            dict(
                                session_id=ref.session_id,
                                submission_id=path,
                                text="paper",
                                surface="desktop",
                                clarify_batch=True,
                            ),
                        )
                        task = rig.authority.sessions[ref.session_id].task
                        if task:
                            await asyncio.wait_for(task, 15)
                        if errors:
                            raise errors[0]
                        self.assertEqual(len(results), 1)
                        outputs = results.pop()
                        if path == "revoked":
                            self.assertUnsupportedTurn(outputs)
                        else:
                            self.assertOwnerTurn(outputs)
                    await conn.close()
                finally:
                    await relay._end(c)
            finally:
                await gen.aclose()
