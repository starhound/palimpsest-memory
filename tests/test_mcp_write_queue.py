"""Explicit opt-in write waiting never implies retrying a mutation."""

import asyncio
import threading
import unittest
from unittest.mock import patch

from adapters import palimpsest_mcp as adapter


class McpWriteQueueTests(unittest.IsolatedAsyncioTestCase):
    def configured(self, size=2, timeout=1000, shared=2):
        with patch.dict(
            "os.environ",
            {
                "PALIMPSEST_MCP_EXECUTION_WORKERS": str(shared),
                "PALIMPSEST_MCP_EXECUTION_READS": "1",
                "PALIMPSEST_MCP_EXECUTION_WRITES": "1",
                "PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE": str(size),
                "PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE_TIMEOUT_MS": str(timeout),
            },
        ):
            return adapter.StrictFastMCP("write-queue-fixture")

    def test_invalid_write_queue_refuses_before_db_without_value_echo(self):
        import os
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        for name, value in (
            ("WRITE_QUEUE", "-1"),
            ("WRITE_QUEUE", "257"),
            ("WRITE_QUEUE", "01"),
            ("WRITE_QUEUE", "SENSITIVE-fixture"),
            ("WRITE_QUEUE_TIMEOUT_MS", "0"),
            ("WRITE_QUEUE_TIMEOUT_MS", "30001"),
            ("WRITE_QUEUE_TIMEOUT_MS", "1.0"),
        ):
            with (
                self.subTest(name=name, value=value),
                patch.dict(os.environ, {"PALIMPSEST_MCP_EXECUTION_" + name: value}),
            ):
                with self.assertRaisesRegex(
                    ValueError, "invalid MCP write queue limits"
                ) as caught:
                    adapter.StrictFastMCP("invalid-write-queue")
                self.assertNotIn("SENSITIVE", str(caught.exception))
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "absent" / "memory.db"
            for module in ("adapters.palimpsest_mcp", "adapters.palimpsest_mcp_http"):
                result = subprocess.run(
                    [sys.executable, "-m", module, "--db", str(db), "--help"],
                    env=dict(
                        os.environ,
                        PYTHONPATH=".",
                        PALIMPSEST_MCP_EXECUTION_WRITE_QUEUE="SENSITIVE-fixture",
                    ),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("invalid MCP write queue limits", result.stderr)
                self.assertNotIn("SENSITIVE", result.stderr)
                self.assertFalse(db.parent.exists())

    async def test_fifo_write_waiters_do_not_occupy_workers_or_block_reads(self):
        from mcp.server.fastmcp.exceptions import ToolError

        server = self.configured()
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_remember(value: int) -> dict:
            calls.append(value)
            if value == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return {"value": value}

        @server.tool()
        def memory_health() -> dict:
            return {"read_progress": True}

        tasks = [asyncio.create_task(server.call_tool("memory_remember", {"value": 1}))]
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            for value in (2, 3):
                tasks.append(
                    asyncio.create_task(
                        server.call_tool("memory_remember", {"value": value})
                    )
                )
                await asyncio.sleep(0)
                self.assertFalse(
                    tasks[-1].done(), "configured write queue must wait, not refuse"
                )
            self.assertEqual(calls, [1])
            self.assertTrue(server._execution_slots.acquire(blocking=False))
            server._execution_slots.release()
            self.assertIn(
                '"read_progress":true',
                str(await server.call_tool("memory_health", {})).replace(" ", ""),
            )
            with self.assertRaisesRegex(ToolError, "execution not admitted"):
                await server.call_tool("memory_remember", {"value": 4})
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 3)
            self.assertEqual(calls, [1, 2, 3])
            self.assertEqual(len(server._execution_write_queue._pending), 0)
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_cancelled_write_never_invokes_later(self):
        await self.cancel_or_expire(True)

    async def test_expired_write_never_invokes_later(self):
        await self.cancel_or_expire(False)

    async def cancel_or_expire(self, cancel):
        from mcp.server.fastmcp.exceptions import ToolError

        server = self.configured(timeout=100)
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_remember(value: int) -> dict:
            calls.append(value)
            if value == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return {"value": value}

        active = asyncio.create_task(server.call_tool("memory_remember", {"value": 1}))
        waiting = None
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            waiting = asyncio.create_task(
                server.call_tool("memory_remember", {"value": 2})
            )
            await asyncio.sleep(0)
            self.assertFalse(waiting.done())
            if cancel:
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
            else:
                with self.assertRaisesRegex(ToolError, "execution not admitted"):
                    await asyncio.wait_for(waiting, 2)
            self.assertEqual(len(server._execution_write_queue._pending), 0)
            active.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await active
            self.assertFalse(server._execution_writes.acquire(blocking=False))
            recovered = asyncio.create_task(
                server.call_tool("memory_remember", {"value": 3})
            )
            release.set()
            await asyncio.wait_for(recovered, 3)
            self.assertEqual(calls, [1, 3])
        finally:
            release.set()
            await asyncio.gather(
                active, *([waiting] if waiting else []), return_exceptions=True
            )

    async def test_read_completion_wakes_write_waiter_for_shared_capacity(self):
        server = self.configured(shared=1)
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_health() -> dict:
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic release deadline")
            return {"ok": True}

        @server.tool()
        def memory_remember() -> dict:
            calls.append(True)
            return {"ok": True}

        active = asyncio.create_task(server.call_tool("memory_health", {}))
        waiting = None
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            waiting = asyncio.create_task(server.call_tool("memory_remember", {}))
            await asyncio.sleep(0)
            self.assertFalse(waiting.done())
            release.set()
            await asyncio.wait_for(asyncio.gather(active, waiting), 3)
            self.assertEqual(calls, [True])
        finally:
            release.set()
            await asyncio.gather(
                active, *([waiting] if waiting else []), return_exceptions=True
            )

    async def test_zero_default_and_custom_tools_do_not_queue(self):
        from mcp.server.fastmcp.exceptions import ToolError
        from mcp.types import ToolAnnotations

        server = self.configured(size=0)
        self.assertEqual(server._execution_write_queue.capacity, 0)
        calls = []

        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def memory_forget() -> dict:
            calls.append(True)
            return {}

        server._execution_writes.acquire()
        try:
            with self.assertRaisesRegex(ToolError, "execution not admitted"):
                await server.call_tool("memory_forget", {})
            self.assertEqual(calls, [])
        finally:
            server._execution_writes.release()
        server = self.configured()

        @server.tool()
        def custom_probe() -> dict:
            calls.append(True)
            return {}

        server._execution_slots.acquire()
        server._execution_slots.acquire()
        try:
            with self.assertRaisesRegex(ToolError, "execution not admitted"):
                await server.call_tool("custom_probe", {})
            self.assertEqual(len(server._execution_write_queue._pending), 0)
            self.assertEqual(calls, [])
        finally:
            server._execution_slots.release()
            server._execution_slots.release()


class McpWriteQueueProtocolTests(unittest.IsolatedAsyncioTestCase):
    from tests import test_mcp_body_admission as fixtures

    setUp = fixtures.McpBodyAdmissionTests.setUp

    async def test_authenticated_queued_replay_commits_once_and_preserves_scope(self):
        import json

        import httpx

        from adapters import palimpsest_mcp_http as transport

        server = McpWriteQueueTests.configured(self, timeout=3000)
        with self.service.store.read_connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
        server.add_tool(adapter.memory_remember)
        server.add_tool(adapter.memory_health)
        entered, release = threading.Event(), threading.Event()
        original = self.service.dispatch
        dispatched = []

        def dispatch(operation, args, **kwargs):
            dispatched.append((operation, kwargs["principal"].agent))
            if operation == "remember" and args["request_id"] == "held-write":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return original(operation, args, **kwargs)

        def call(key):
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "memory_remember",
                    "arguments": {
                        "content": "Synthetic queued write",
                        "source": "fixture",
                        "request_id": key,
                    },
                },
            }

        def parsed(response):
            self.assertEqual(response.status_code, 200)
            result = response.json()["result"]
            self.assertFalse(result.get("isError", False), response.text)
            return json.loads(result["content"][0]["text"])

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
                            headers=self.headers if headers is None else headers,
                            json=payload,
                        )

                    initialize = await post(
                        self.fixtures.McpBodyAdmissionTests.document(self)
                    )
                    self.assertIn("serverInfo", initialize.json()["result"])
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
                        active = asyncio.create_task(post(call("held-write")))
                        waiting = []
                        try:
                            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                            queue = server._execution_write_queue
                            original_acquire = queue.acquire
                            queued = asyncio.Event()

                            async def observe(*args, **kwargs):
                                queued.set()
                                return await original_acquire(*args, **kwargs)

                            with patch.object(queue, "acquire", side_effect=observe):
                                for _ in range(2):
                                    queued.clear()
                                    waiting.append(
                                        asyncio.create_task(post(call("queued-replay")))
                                    )
                                    await asyncio.wait_for(queued.wait(), 3)
                                    self.assertFalse(waiting[-1].done())
                                overflow = await post(call("overflow-write"))
                                self.assertTrue(overflow.json()["result"]["isError"])
                                self.assertNotIn("Synthetic queued", overflow.text)
                                self.assertEqual(dispatched, [("remember", "writer")])
                                self.assertEqual(
                                    (await post(call("unauthorized"), {})).status_code,
                                    401,
                                )
                                self.assertEqual(
                                    (
                                        await post(
                                            call("forged"),
                                            {
                                                **self.headers,
                                                "X-Palimpsest-Workspace": "foreign",
                                            },
                                        )
                                    ).status_code,
                                    403,
                                )
                                health = parsed(
                                    await post(
                                        {
                                            "jsonrpc": "2.0",
                                            "id": 1,
                                            "method": "tools/call",
                                            "params": {
                                                "name": "memory_health",
                                                "arguments": {},
                                            },
                                        }
                                    )
                                )
                                self.assertIsInstance(health, dict)
                                release.set()
                                parsed(await asyncio.wait_for(active, 3))
                                results = [
                                    parsed(r)
                                    for r in await asyncio.wait_for(
                                        asyncio.gather(*waiting), 3
                                    )
                                ]
                                self.assertEqual(results[0], results[1])
                                self.assertEqual(
                                    parsed(await post(call("queued-replay"))),
                                    results[0],
                                )
                                with self.service.store.read_connection() as db:
                                    count = db.execute(
                                        "SELECT COUNT(*) FROM memories WHERE content = ?",
                                        ("Synthetic queued write",),
                                    ).fetchone()[0]
                                self.assertEqual(count, 2)
                                self.assertEqual(len(queue._pending), 0)
                                self.assertEqual(
                                    {actor for _, actor in dispatched}, {"writer"}
                                )
                                self.observations = {
                                    "queued_requests": 2,
                                    "unique_queued_commits": 1,
                                    "replay_equal": True,
                                    "overflow_invocations": 0,
                                    "total_fixture_facts": count,
                                    "unauthenticated_status": 401,
                                    "forged_scope_status": 403,
                                    "opposite_read_progress": True,
                                }
                        finally:
                            release.set()
                            await asyncio.gather(
                                active, *waiting, return_exceptions=True
                            )


if __name__ == "__main__":
    unittest.main()
