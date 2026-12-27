"""Synthetic owner, real Basic session, ticket, gateway FIFO and provider dispatch."""

import asyncio
import pytest
import hermes_bootstrap  # noqa: F401
from tests import hermes_admission_acceptance as base
from tests import hermes_relay_acceptance as relay


class DashboardQueueAcceptance(base.Fixture):
    def test_ticket_to_queued_evidence_and_logout(self):
        asyncio.run(self.chat())

    async def chat(self):
        with pytest.MonkeyPatch.context() as patch:
            gen = relay.rig.__wrapped__(patch)
            rig = await anext(gen)
            self.assertEqual(rig.home, self.home)
            try:
                from plugins.dashboard_auth.basic import (
                    BasicAuthProvider,
                    hash_password,
                )
                from hermes_cli import (
                    dashboard_auth,
                    web_server_chat,
                    web_server_session_relay as mod,
                )
                from hermes_cli.dashboard_auth import routes
                from hermes_cli.web_session_sockets import GATEWAY_SOCKET
                from types import SimpleNamespace as N
                import secrets
                import hashlib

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
                from hermes_cli.private_dashboard_login import proof
                from dataclasses import replace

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
                ticket = (await routes.api_auth_ws_ticket(req))["ticket"]
                ws = relay._Client()
                ws.query_params = {"ticket": ticket}
                ws.headers = {}
                ws.scope = {}
                assert (
                    web_server_chat._consume_ws_ticket(
                        ws, lambda *_: None, GATEWAY_SOCKET, auth_required=True
                    )[0]
                    is None
                )
                task = asyncio.create_task(
                    mod.SessionRelay(rig.home).relay(ws, ws._hermes_auth_identity, None)
                )
                for _ in range(100):
                    if rig.sockets:
                        break
                    await asyncio.sleep(0.02)
                if task.done():
                    task.result()
                c = N(client=ws, task=task, gateway=rig.sockets[-1])
                await asyncio.sleep(0.15)
                try:
                    calls = (
                        ("palimpsest_cognition_status", {}),
                        ("palimpsest_cognition_evidence", {"query": "paper"}),
                    )
                    from gateway.session_controls import AuthorityConnection
                    from gateway.session_local import create_local_session
                    from gateway.run_turn_runner import TurnRunner
                    from gateway.turn_context import TurnContext
                    from agent.inline_tool_executors import resolve_invoke_tool_executor
                    from agent.tool_executor import (
                        _ToolCallRef,
                        _resolve_sequential_dispatch,
                    )
                    from types import SimpleNamespace as NS
                    import json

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
                    for path in ("invoke", "sequential", "revoked"):
                        if path == "revoked":
                            self.calls.clear()
                            auth.revoke_access_session(
                                access_token=session.access_token
                            )
                            await asyncio.sleep(0.2)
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
                        outputs = results.pop()
                        if path == "revoked":
                            self.assertNotEqual(outputs[0].get("state"), "available")
                            self.assertNotIn("evidence", outputs[1])
                            self.assertNoAuthorityTraffic()
                            break
                        self.assertEqual(outputs[0]["state"], "available", outputs[0])
                        self.assertEqual(outputs[1]["status"], "ok", outputs[1])
                        self.assertEqual(
                            [e["id"] for e in outputs[1]["evidence"]], [self.ident]
                        )
                        self.assertTrue(outputs[1]["read_only"])
                    await conn.close()
                finally:
                    await relay._end(c)
            finally:
                await gen.aclose()
