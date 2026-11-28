"""Bounded MCP execution: real tool manager, context and cancellation boundaries."""

import asyncio
import threading
import unittest
from unittest.mock import patch

import httpx

from adapters import palimpsest_mcp as adapter
from adapters import palimpsest_mcp_http as transport
from tests import test_mcp_body_admission as fixtures


class McpExecutionTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.McpBodyAdmissionTests.setUp

    async def test_sync_tool_yields_event_loop_and_preserves_schema(self):
        server = adapter.StrictFastMCP("execution-fixture")
        entered, release = threading.Event(), threading.Event()
        owner = threading.get_ident()
        workers = []

        @server.tool()
        def blocking(value: int = 7) -> dict:
            """Synthetic bounded blocking tool."""
            workers.append(threading.get_ident())
            entered.set()
            if not release.wait(5):
                return {"released": False}
            return {"released": True, "value": value}

        task = asyncio.create_task(server.call_tool("blocking", {}))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            self.assertFalse(task.done(), "synchronous tool blocked the loop")
            release.set()
            result = await task
            self.assertIn('"released":true', str(result).replace(" ", ""))
            self.assertNotEqual(workers, [owner])
            tools = await server.list_tools()
            self.assertEqual(tools[0].inputSchema["properties"]["value"]["default"], 7)
            self.assertEqual(
                tools[0].inputSchema["properties"]["value"]["type"], "integer"
            )
            self.assertFalse(tools[0].inputSchema["additionalProperties"])
        finally:
            release.set()
            await task

    async def test_full_execution_boundary_refuses_without_calling_overflow(self):
        from mcp.server.fastmcp.exceptions import ToolError

        server = adapter.StrictFastMCP("bounded-fixture")
        entered, release = threading.Event(), threading.Event()
        lock = threading.Lock()
        count = 0
        overflow_calls = []

        @server.tool()
        def held() -> dict:
            nonlocal count
            with lock:
                count += 1
                if count == 32:
                    entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic release deadline")
            return {"ok": True}

        @server.tool()
        def overflow() -> dict:
            overflow_calls.append(True)
            return {"ok": True}

        tasks = [asyncio.create_task(server.call_tool("held", {})) for _ in range(32)]
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            with self.assertRaisesRegex(ToolError, "execution not admitted"):
                await server.call_tool("overflow", {})
            self.assertEqual(overflow_calls, [])
        finally:
            release.set()
            await asyncio.gather(*tasks)
        await server.call_tool("overflow", {})
        self.assertEqual(overflow_calls, [True])

    async def test_cancelled_active_worker_retains_slot_until_real_completion(self):
        from mcp.server.fastmcp.exceptions import ToolError

        server = adapter.StrictFastMCP("cancel-fixture")
        server._execution_slots = threading.BoundedSemaphore(1)
        entered, release, finished = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        calls = []

        @server.tool()
        def held() -> dict:
            entered.set()
            try:
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
                return {"ok": True}
            finally:
                finished.set()

        @server.tool()
        def probe() -> dict:
            calls.append(True)
            return {"ok": True}

        task = asyncio.create_task(server.call_tool("held", {}))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaisesRegex(ToolError, "execution not admitted"):
                await server.call_tool("probe", {})
            self.assertEqual(calls, [])
        finally:
            release.set()
            self.assertTrue(await asyncio.to_thread(finished.wait, 3))
        await server.call_tool("probe", {})
        self.assertEqual(calls, [True])

    async def test_cancel_before_worker_start_has_no_late_invocation_or_slot_leak(self):
        from adapters.mcp_execution import offload

        slots = threading.BoundedSemaphore(1)
        entered = asyncio.Event()
        pending = []
        calls = []

        async def delayed(fn, **kwargs):
            pending.append(fn)
            entered.set()
            await asyncio.Event().wait()

        wrapped = offload(lambda: calls.append(True), slots)
        with patch(
            "adapters.mcp_execution.anyio.to_thread.run_sync", side_effect=delayed
        ):
            task = asyncio.create_task(wrapped())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNone(pending[0]())
        self.assertEqual(calls, [])
        await wrapped()
        self.assertEqual(calls, [True])

    async def test_worker_exception_recovers_and_async_tools_remain_async(self):
        from mcp.server.fastmcp.exceptions import ToolError

        server = adapter.StrictFastMCP("failure-fixture")
        server._execution_slots = threading.BoundedSemaphore(1)
        owner = threading.get_ident()

        @server.tool()
        def failing() -> dict:
            raise ValueError("synthetic original refusal")

        @server.tool()
        async def asynchronous() -> dict:
            self.assertEqual(threading.get_ident(), owner)
            return {"ok": True}

        with self.assertRaisesRegex(ToolError, "synthetic original refusal"):
            await server.call_tool("failing", {})
        self.assertTrue(server._execution_slots.acquire(blocking=False))
        try:
            await server.call_tool("asynchronous", {})
        finally:
            server._execution_slots.release()
        with self.assertRaisesRegex(ToolError, "synthetic original refusal"):
            await server.call_tool("failing", {})

    async def test_authenticated_protocol_progress_and_scope_in_worker(self):
        with self.subTest(surface="authenticated-http"):
            service = self.service
            with service.store.read_connection() as db:
                db.execute("PRAGMA journal_mode=WAL")
            app = transport.create_app(service)
            entered, release = threading.Event(), threading.Event()
            original = service.dispatch
            owners = []

            def dispatch(operation, args, **kwargs):
                if operation == "remember":
                    owners.append(kwargs["principal"].agent)
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("synthetic worker was not released")
                return original(operation, args, **kwargs)

            headers = self.headers

            def document(name, arguments):
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }

            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    with patch.object(service, "dispatch", side_effect=dispatch):
                        payload = document(
                            "memory_remember",
                            {
                                "content": "Synthetic execution evidence",
                                "source": "fixture",
                                "request_id": "execution-replay",
                            },
                        )
                        task = asyncio.create_task(
                            client.post("/mcp", headers=headers, json=payload)
                        )
                        try:
                            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                            self.assertFalse(
                                task.done(), "write stalled unrelated protocol requests"
                            )
                            response = await client.post(
                                "/mcp",
                                headers=headers,
                                json=document("memory_health", {}),
                            )
                            self.assertEqual(response.status_code, 200, response.text)
                            self.assertFalse(
                                response.json()["result"].get("isError", False),
                                response.text,
                            )
                            release.set()
                            response = await task
                            self.assertFalse(
                                response.json()["result"].get("isError", False),
                                response.text,
                            )
                            replay = await client.post(
                                "/mcp", headers=headers, json=payload
                            )
                            self.assertEqual(
                                replay.json()["result"], response.json()["result"]
                            )
                            self.assertEqual(len(owners), 2)
                            self.assertEqual(len(set(owners)), 1)
                            self.assertEqual(
                                (await client.post("/mcp", json=payload)).status_code,
                                401,
                            )
                            self.assertEqual(
                                (
                                    await client.post(
                                        "/mcp",
                                        headers={
                                            **headers,
                                            "X-Palimpsest-Workspace": "foreign",
                                        },
                                        json=payload,
                                    )
                                ).status_code,
                                403,
                            )
                            with service.store.read_connection() as db:
                                self.assertEqual(
                                    db.execute(
                                        "SELECT count(*) FROM memories"
                                    ).fetchone()[0],
                                    1,
                                )
                        finally:
                            release.set()
                            await task


if __name__ == "__main__":
    unittest.main()
