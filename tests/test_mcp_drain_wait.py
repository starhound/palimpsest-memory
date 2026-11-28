"""Bounded terminal MCP lifecycle waiting does not cancel active mutations."""

import asyncio
import threading
import unittest
from unittest.mock import patch

from adapters import palimpsest_mcp as adapter


class McpDrainWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_opted_in_lifespan_waits_for_active_canonical_write(self):
        server = adapter.StrictFastMCP("bounded-exit-fixture")
        entered, release = threading.Event(), threading.Event()
        drained = asyncio.Event()
        original = server.begin_execution_drain
        calls = []

        @server.tool()
        def memory_remember() -> dict:
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic worker deadline")
            calls.append("commit")
            return {"committed": True}

        def observed_drain():
            original()
            drained.set()

        app = server.streamable_http_app(drain_on_exit=True)
        started, exit_requested = asyncio.Event(), asyncio.Event()

        async def host():
            async with app.router.lifespan_context(app):
                started.set()
                await exit_requested.wait()

        with patch.object(server, "begin_execution_drain", observed_drain):
            exiting = asyncio.create_task(host())
            await asyncio.wait_for(started.wait(), 2)
            active = asyncio.create_task(server.call_tool("memory_remember", {}))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                exit_requested.set()
                await asyncio.wait_for(drained.wait(), 2)
                done, _ = await asyncio.wait({exiting}, timeout=0.05)
                self.assertFalse(
                    done, "lifespan exited while admitted write was active"
                )
                release.set()
                result = await asyncio.wait_for(active, 2)
                await asyncio.wait_for(exiting, 2)
                self.assertIn("committed", str(result))
                self.assertEqual(calls, ["commit"])
            finally:
                release.set()
                exit_requested.set()
                await asyncio.gather(active, exiting, return_exceptions=True)

    async def test_invalid_deadlines_do_not_terminally_close_admission(self):
        for value in (True, False, -1, 30001, 1.5, "30", None):
            with self.subTest(value=type(value).__name__):
                server = adapter.StrictFastMCP("invalid-deadline-fixture")
                with self.assertRaisesRegex(ValueError, "invalid MCP drain deadline"):
                    await server.drain_execution(timeout_ms=value)
                self.assertFalse(server._execution_read_queue._closed)
                self.assertFalse(server._execution_write_queue._closed)

    async def test_timeout_retains_real_occupancy_until_write_finishes(self):
        server = adapter.StrictFastMCP("timeout-fixture")
        entered, release = threading.Event(), threading.Event()

        @server.tool()
        def memory_remember() -> dict:
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic worker deadline")
            return {"committed_after_timeout": True}

        active = asyncio.create_task(server.call_tool("memory_remember", {}))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            self.assertFalse(
                await asyncio.wait_for(server.drain_execution(timeout_ms=30), 1)
            )
            self.assertFalse(server._execution_write_queue.idle())
            self.assertFalse(active.done())
            release.set()
            self.assertIn(
                "committed_after_timeout", str(await asyncio.wait_for(active, 2))
            )
            self.assertTrue(await server.drain_execution(timeout_ms=0))
        finally:
            release.set()
            await asyncio.gather(active, return_exceptions=True)

    async def test_tool_failure_releases_drain_occupancy(self):
        server = adapter.StrictFastMCP("failure-fixture")

        @server.tool()
        def memory_health() -> dict:
            raise RuntimeError("synthetic tool fault")

        with self.assertRaisesRegex(Exception, "synthetic tool fault"):
            await server.call_tool("memory_health", {})
        self.assertTrue(await server.drain_execution(timeout_ms=0))

    async def test_explicit_lifespan_deadline_is_validated_before_app_creation(self):
        server = adapter.StrictFastMCP("lifespan-deadline-fixture")
        for value in (True, -1, 30001, "30", None):
            with self.subTest(value=type(value).__name__):
                with self.assertRaisesRegex(ValueError, "invalid MCP drain deadline"):
                    server.streamable_http_app(
                        drain_on_exit=True, drain_timeout_ms=value
                    )
        app = server.streamable_http_app(drain_on_exit=True, drain_timeout_ms=0)
        async with app.router.lifespan_context(app):
            pass
        self.assertTrue(await server.drain_execution(timeout_ms=0))

    async def test_lifespan_timeout_warns_without_cancelling_active_write(self):
        server = adapter.StrictFastMCP("exit-timeout-fixture")
        entered, release = threading.Event(), threading.Event()
        started, exit_requested = asyncio.Event(), asyncio.Event()

        @server.tool()
        def memory_remember() -> dict:
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic worker deadline")
            return {"committed_after_exit": True}

        app = server.streamable_http_app(drain_on_exit=True, drain_timeout_ms=20)

        async def host():
            async with app.router.lifespan_context(app):
                started.set()
                await exit_requested.wait()

        exiting = asyncio.create_task(host())
        await asyncio.wait_for(started.wait(), 2)
        active = asyncio.create_task(server.call_tool("memory_remember", {}))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            with self.assertLogs(adapter.__name__, level="WARNING") as logs:
                exit_requested.set()
                await asyncio.wait_for(exiting, 2)
            self.assertEqual(len(logs.records), 1)
            self.assertEqual(
                logs.records[0].getMessage(),
                "MCP drain deadline reached; active outcomes remain unknown",
            )
            self.assertFalse(active.done())
            self.assertFalse(server._execution_write_queue.idle())
            release.set()
            self.assertIn(
                "committed_after_exit", str(await asyncio.wait_for(active, 2))
            )
            self.assertTrue(await server.drain_execution(timeout_ms=0))
        finally:
            release.set()
            exit_requested.set()
            await asyncio.gather(active, exiting, return_exceptions=True)

    async def test_cancelled_prestart_call_does_not_leave_phantom_occupancy(self):
        server = adapter.StrictFastMCP("prestart-cancel-fixture")
        admitted, launch = asyncio.Event(), asyncio.Event()
        calls = []

        @server.tool()
        def memory_health() -> dict:
            calls.append(True)
            return {"healthy": True}

        async def not_started(function, **kwargs):
            admitted.set()
            await launch.wait()
            return function()

        with patch(
            "adapters.mcp_execution.anyio.to_thread.run_sync", side_effect=not_started
        ):
            task = asyncio.create_task(server.call_tool("memory_health", {}))
            await asyncio.wait_for(admitted.wait(), 2)
            self.assertFalse(server._execution_read_queue.idle())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(calls, [])
        self.assertTrue(await server.drain_execution(timeout_ms=0))


class McpDrainWaitProtocolTests(unittest.IsolatedAsyncioTestCase):
    from tests import test_mcp_body_admission as fixtures
    from tests import test_mcp_queue_drain as drain_fixtures

    setUp = fixtures.McpBodyAdmissionTests.setUp

    async def test_authenticated_timeout_then_commit_readback(
        self,
    ):
        import json

        import httpx

        from adapters import palimpsest_mcp_http as transport

        server = self.drain_fixtures.McpQueueDrainTests.configured(self)
        server.add_tool(adapter.memory_remember)
        server.add_tool(adapter.memory_health)
        with self.service.store.read_connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
        entered, release = threading.Event(), threading.Event()
        original = self.service.dispatch
        dispatched = []

        def dispatch(operation, args, **kwargs):
            dispatched.append((operation, args.get("request_id")))
            if operation == "remember":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic deadline")
            return original(operation, args, **kwargs)

        def call(key):
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "memory_remember",
                    "arguments": {
                        "content": "Synthetic drain write",
                        "source": "fixture",
                        "request_id": key,
                    },
                },
            }

        with patch.object(adapter, "mcp", server):
            app = transport.create_app(self.service)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:

                    async def post(payload, headers=None):
                        return await client.post(
                            "/mcp",
                            json=payload,
                            headers=self.headers if headers is None else headers,
                        )

                    initialized = await post(
                        self.fixtures.McpBodyAdmissionTests.document(self)
                    )
                    self.assertIn("serverInfo", initialized.json()["result"])
                    listed = await post(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/list",
                            "params": {},
                        }
                    )
                    self.assertIn(
                        "memory_remember",
                        {t["name"] for t in listed.json()["result"]["tools"]},
                    )
                    with patch.object(self.service, "dispatch", side_effect=dispatch):
                        active = asyncio.create_task(post(call("drain-active")))
                        waiting = []
                        try:
                            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                            queue = server._execution_write_queue
                            acquire = queue.acquire
                            queued = asyncio.Event()

                            async def observe(*args, **kwargs):
                                queued.set()
                                return await acquire(*args, **kwargs)

                            with patch.object(queue, "acquire", side_effect=observe):
                                for key in ("drain-pending-1", "drain-pending-2"):
                                    queued.clear()
                                    waiting.append(asyncio.create_task(post(call(key))))
                                    await asyncio.wait_for(queued.wait(), 2)
                                    self.assertFalse(waiting[-1].done())
                            self.assertFalse(
                                await server.drain_execution(timeout_ms=30)
                            )
                            responses = await asyncio.wait_for(
                                asyncio.gather(*waiting), 1
                            )
                            responses.append(await post(call("drain-new")))
                            for response in responses:
                                self.assertEqual(response.status_code, 200)
                                self.assertTrue(response.json()["result"]["isError"])
                                self.assertIn("execution not admitted", response.text)
                                self.assertNotIn("Synthetic drain", response.text)
                            self.assertEqual(dispatched, [("remember", "drain-active")])
                            self.assertEqual(
                                (await post(call("unauthorized"), {})).status_code, 401
                            )
                            self.assertEqual(
                                (
                                    await post(
                                        call("foreign"),
                                        {
                                            **self.headers,
                                            "X-Palimpsest-Workspace": "foreign",
                                        },
                                    )
                                ).status_code,
                                403,
                            )
                            self.assertFalse(
                                server._execution_writes.acquire(blocking=False)
                            )
                            release.set()
                            result = (await asyncio.wait_for(active, 2)).json()[
                                "result"
                            ]
                            self.assertFalse(result.get("isError", False))
                            stored = json.loads(result["content"][0]["text"])
                            self.assertIsInstance(stored, dict)
                            with self.service.store.read_connection() as db:
                                count = db.execute(
                                    "SELECT COUNT(*) FROM memories WHERE content = ?",
                                    ("Synthetic drain write",),
                                ).fetchone()[0]
                            self.assertEqual(count, 1)
                            self.assertTrue(await server.drain_execution(timeout_ms=30))
                            self.assertEqual(dispatched, [("remember", "drain-active")])
                            self.observations = {
                                "queued_writes_refused": 2,
                                "new_writes_refused": 1,
                                "pending_or_new_invocations": 0,
                                "active_commit_count": count,
                                "unauthenticated_status": 401,
                                "forged_scope_status": 403,
                                "active_occupancy_retained": True,
                                "terminal_drain_not_rollback": True,
                            }
                        finally:
                            release.set()
                            await asyncio.gather(
                                active, *waiting, return_exceptions=True
                            )
