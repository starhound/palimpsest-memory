"""Terminal drain fences queue admission, not the outcome of active writes."""

import asyncio
import threading
import unittest
from unittest.mock import patch

from adapters import palimpsest_mcp as adapter


class McpQueueDrainTests(unittest.IsolatedAsyncioTestCase):
    def configured(self, capacity=2):
        with patch.dict(
            "os.environ",
            {
                "PALIMPSEST_MCP_EXECUTION_WORKERS": "2",
                "PALIMPSEST_MCP_EXECUTION_READS": "1",
                "PALIMPSEST_MCP_EXECUTION_WRITES": "1",
                "PALIMPSEST_MCP_EXECUTION_READ_QUEUE": str(capacity),
                "PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE": str(capacity),
                "PALIMPSEST_MCP_EXECUTION_READ_QUEUE_TIMEOUT_MS": "3000",
                "PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE_TIMEOUT_MS": "3000",
            },
        ):
            return adapter.StrictFastMCP("terminal-drain-fixture")

    async def test_http_lifespan_exit_refuses_new_canonical_write(self):
        from mcp.server.fastmcp.exceptions import ToolError

        server = self.configured()
        calls = []

        @server.tool()
        def memory_remember() -> dict:
            calls.append(True)
            return {"committed": True}

        app = server.streamable_http_app(drain_on_exit=True)
        async with app.router.lifespan_context(app):
            self.assertIn(
                "committed", str(await server.call_tool("memory_remember", {}))
            )
        with self.assertRaisesRegex(
            ToolError, "execution not admitted; no tool invocation"
        ):
            await server.call_tool("memory_remember", {})
        self.assertEqual(calls, [True])

    async def test_default_http_lifespan_preserves_registry_reuse(self):
        server = self.configured()

        @server.tool()
        def memory_health() -> dict:
            return {"default_registry_reusable": True}

        app = server.streamable_http_app()
        async with app.router.lifespan_context(app):
            pass
        self.assertIn(
            "default_registry_reusable",
            str(await server.call_tool("memory_health", {})),
        )

    async def test_drain_fences_admitted_but_not_started_write(self):
        import anyio
        from mcp.server.fastmcp.exceptions import ToolError

        server = self.configured()
        calls = []
        admitted, start = asyncio.Event(), asyncio.Event()
        original = anyio.to_thread.run_sync

        @server.tool()
        def memory_remember() -> dict:
            calls.append(True)
            return {"committed": True}

        async def delayed(function, **kwargs):
            admitted.set()
            await start.wait()
            return await original(function, **kwargs)

        with patch(
            "adapters.mcp_execution.anyio.to_thread.run_sync", side_effect=delayed
        ):
            task = asyncio.create_task(server.call_tool("memory_remember", {}))
            try:
                await asyncio.wait_for(admitted.wait(), 2)
                server.begin_execution_drain()
                start.set()
                with self.assertRaisesRegex(ToolError, "not admitted; no tool invocation"):
                    await asyncio.wait_for(task, 2)
                self.assertEqual(calls, [])
                self.assertTrue(server._execution_writes.acquire(blocking=False))
                server._execution_writes.release()
            finally:
                start.set()
                await asyncio.gather(task, return_exceptions=True)

    async def test_drain_wakes_every_pending_lane_and_preserves_active_occupancy(self):
        await self.check_active_and_pending(2)

    async def test_zero_queue_also_refuses_after_drain(self):
        await self.check_active_and_pending(0)

    async def check_active_and_pending(self, capacity):
        from mcp.server.fastmcp.exceptions import ToolError

        server = self.configured(capacity)
        entered = [threading.Event(), threading.Event()]
        release = threading.Event()
        calls = []

        @server.tool()
        def memory_remember() -> dict:
            calls.append("write")
            entered[0].set()
            if not release.wait(5):
                raise RuntimeError("synthetic deadline")
            return {"active_write_finished": True}

        @server.tool()
        def memory_health() -> dict:
            calls.append("read")
            entered[1].set()
            if not release.wait(5):
                raise RuntimeError("synthetic deadline")
            return {"active_read_finished": True}

        active = [
            asyncio.create_task(server.call_tool(name, {}))
            for name in ("memory_remember", "memory_health")
        ]
        waiting = []
        try:
            for event in entered:
                self.assertTrue(await asyncio.to_thread(event.wait, 2))
            if capacity:
                for name in ("memory_remember", "memory_health"):
                    for _ in range(2):
                        waiting.append(asyncio.create_task(server.call_tool(name, {})))
                await asyncio.sleep(0)
                self.assertEqual(len(server._execution_read_queue._pending), 2)
                self.assertEqual(len(server._execution_write_queue._pending), 2)
            server.begin_execution_drain()
            server.begin_execution_drain()  # Terminal/idempotent, no reopening.
            for task in waiting:
                with self.assertRaisesRegex(ToolError, "not admitted"):
                    await asyncio.wait_for(task, 1)
            for name in ("memory_remember", "memory_health"):
                refusal = (
                    "read not admitted; caller may retry; no tool invocation"
                    if name == "memory_health"
                    else "execution not admitted; no tool invocation"
                )
                with self.assertRaisesRegex(ToolError, refusal):
                    await server.call_tool(name, {})
            self.assertFalse(server._execution_slots.acquire(blocking=False))
            self.assertFalse(server._execution_writes.acquire(blocking=False))
            self.assertFalse(server._execution_reads.acquire(blocking=False))
            release.set()
            results = await asyncio.wait_for(asyncio.gather(*active), 2)
            self.assertTrue(all("finished" in str(result) for result in results))
            self.assertCountEqual(calls, ["write", "read"])
            self.assertEqual(len(server._execution_read_queue._pending), 0)
            self.assertEqual(len(server._execution_write_queue._pending), 0)
            self.assertTrue(server._execution_slots.acquire(blocking=False))
            server._execution_slots.release()
        finally:
            release.set()
            await asyncio.gather(*active, *waiting, return_exceptions=True)

    async def test_custom_and_async_contracts_remain_outside_canonical_drain(self):
        server = self.configured()

        @server.tool()
        def custom_probe() -> dict:
            return {"custom": True}

        @server.tool()
        async def memory_health() -> dict:
            return {"async": True}

        server.begin_execution_drain()
        self.assertIn("custom", str(await server.call_tool("custom_probe", {})))
        self.assertIn("async", str(await server.call_tool("memory_health", {})))


class McpQueueDrainProtocolTests(unittest.IsolatedAsyncioTestCase):
    from tests import test_mcp_body_admission as fixtures

    setUp = fixtures.McpBodyAdmissionTests.setUp

    async def test_authenticated_drain_never_invokes_waiting_writes_or_hides_active_commit(
        self,
    ):
        import json

        import httpx

        from adapters import palimpsest_mcp_http as transport

        server = McpQueueDrainTests.configured(self)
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
                            server.begin_execution_drain()
                            responses = await asyncio.wait_for(
                                asyncio.gather(*waiting), 1
                            )
                            responses.append(await post(call("drain-new")))
                            for response in responses:
                                self.assertEqual(response.status_code, 200)
                                self.assertTrue(response.json()["result"]["isError"])
                                self.assertIn("not admitted", response.text)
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


if __name__ == "__main__":
    unittest.main()
