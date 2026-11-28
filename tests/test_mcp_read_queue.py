"""Opt-in MCP reads wait without occupying a synchronous execution worker."""

import asyncio
import threading
import unittest
from unittest.mock import patch

from adapters import palimpsest_mcp as adapter


class McpReadQueueTests(unittest.IsolatedAsyncioTestCase):
    def configured(self, size=2, timeout=1000):
        with patch.dict(
            "os.environ",
            {
                "PALIMPSEST_MCP_EXECUTION_WORKERS": "2",
                "PALIMPSEST_MCP_EXECUTION_READS": "1",
                "PALIMPSEST_MCP_EXECUTION_WRITES": "1",
                "PALIMPSEST_MCP_EXECUTION_READ_QUEUE": str(size),
                "PALIMPSEST_MCP_EXECUTION_READ_QUEUE_TIMEOUT_MS": str(timeout),
            },
        ):
            return adapter.StrictFastMCP("queued-read-fixture")

    def test_invalid_queue_configuration_refuses_without_sensitive_value_echo(self):
        for name, value in (
            ("READ_QUEUE", "-1"),
            ("READ_QUEUE", "257"),
            ("READ_QUEUE", "01"),
            ("READ_QUEUE", "SENSITIVE-queue-fixture"),
            ("READ_QUEUE_TIMEOUT_MS", "0"),
            ("READ_QUEUE_TIMEOUT_MS", "30001"),
            ("READ_QUEUE_TIMEOUT_MS", "1.0"),
        ):
            with self.subTest(name=name, value=value):
                with patch.dict(
                    "os.environ", {"PALIMPSEST_MCP_EXECUTION_" + name: value}
                ):
                    with self.assertRaisesRegex(
                        ValueError, "invalid MCP read queue limits"
                    ) as caught:
                        adapter.StrictFastMCP("invalid-queue-fixture")
                self.assertNotIn("SENSITIVE", str(caught.exception))

    async def test_fifo_overflow_and_write_progress_without_waiting_worker_slots(self):
        from mcp.server.fastmcp.exceptions import ToolError

        server = self.configured()
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_health(value: int) -> dict:
            calls.append(value)
            if value == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return {"value": value}

        @server.tool()
        def memory_remember() -> dict:
            return {"write_progress": True}

        tasks = [asyncio.create_task(server.call_tool("memory_health", {"value": 1}))]
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            for value in (2, 3):
                tasks.append(
                    asyncio.create_task(
                        server.call_tool("memory_health", {"value": value})
                    )
                )
                await asyncio.sleep(0)
                self.assertFalse(tasks[-1].done())
            self.assertTrue(server._execution_slots.acquire(blocking=False))
            server._execution_slots.release()
            self.assertEqual(calls, [1])
            with self.assertRaisesRegex(
                ToolError,
                "^Error executing tool memory_health: read not admitted; caller may retry; no tool invocation$",
            ):
                await server.call_tool("memory_health", {"value": 4})
            self.assertIn(
                '"write_progress":true',
                str(await server.call_tool("memory_remember", {})).replace(" ", ""),
            )
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 3)
            self.assertEqual(calls, [1, 2, 3])
            self.assertEqual(len(server._execution_read_queue._pending), 0)
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_waiting_cancellation_removes_head_without_invocation(self):
        server = self.configured()
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_health(value: int) -> dict:
            calls.append(value)
            if value == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return {"value": value}

        tasks = [asyncio.create_task(server.call_tool("memory_health", {"value": 1}))]
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            for value in (2, 3):
                tasks.append(
                    asyncio.create_task(
                        server.call_tool("memory_health", {"value": value})
                    )
                )
                await asyncio.sleep(0)
            tasks[1].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await tasks[1]
            self.assertEqual(len(server._execution_read_queue._pending), 1)
            release.set()
            await asyncio.wait_for(asyncio.gather(tasks[0], tasks[2]), 3)
            self.assertEqual(calls, [1, 3])
            self.assertEqual(len(server._execution_read_queue._pending), 0)
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_wait_deadline_refuses_then_recovers_without_late_invocation(self):
        from mcp.server.fastmcp.exceptions import ToolError

        server = self.configured(timeout=30)
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_health(value: int) -> dict:
            calls.append(value)
            if value == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return {"value": value}

        first = asyncio.create_task(server.call_tool("memory_health", {"value": 1}))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            with self.assertRaisesRegex(
                ToolError,
                "^Error executing tool memory_health: read not admitted; caller may retry; no tool invocation$",
            ):
                await asyncio.wait_for(
                    server.call_tool("memory_health", {"value": 2}), 2
                )
            self.assertEqual(calls, [1])
            self.assertEqual(len(server._execution_read_queue._pending), 0)
            release.set()
            await first
            await server.call_tool("memory_health", {"value": 3})
            self.assertEqual(calls, [1, 3])
        finally:
            release.set()
            await asyncio.gather(first, return_exceptions=True)

    async def test_active_cancel_keeps_occupancy_and_wakes_queued_read_on_real_finish(
        self,
    ):
        server = self.configured()
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_health(value: int) -> dict:
            calls.append(value)
            if value == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return {"value": value}

        first = asyncio.create_task(server.call_tool("memory_health", {"value": 1}))
        second = None
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            second = asyncio.create_task(
                server.call_tool("memory_health", {"value": 2})
            )
            await asyncio.sleep(0)
            self.assertFalse(second.done())
            self.assertEqual(calls, [1])
            self.assertFalse(server._execution_reads.acquire(blocking=False))
            release.set()
            await asyncio.wait_for(second, 3)
            self.assertEqual(calls, [1, 2])
        finally:
            release.set()
            await asyncio.gather(
                first, *([second] if second else []), return_exceptions=True
            )

    async def test_write_and_unknown_tools_never_join_the_read_queue(self):
        from mcp.server.fastmcp.exceptions import ToolError
        from mcp.types import ToolAnnotations

        server = self.configured()
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_remember() -> dict:
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic release deadline")
            return {"ok": True}

        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def memory_forget() -> dict:
            calls.append("write")
            return {}

        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def custom_probe() -> dict:
            calls.append("unknown")
            return {}

        task = asyncio.create_task(server.call_tool("memory_remember", {}))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            with self.assertRaisesRegex(ToolError, "execution not admitted"):
                await server.call_tool("memory_forget", {})
            self.assertEqual(len(server._execution_read_queue._pending), 0)
            self.assertTrue(server._execution_slots.acquire(blocking=False))
            try:
                with self.assertRaisesRegex(ToolError, "execution not admitted"):
                    await server.call_tool("custom_probe", {})
                self.assertEqual(calls, [])
            finally:
                server._execution_slots.release()
        finally:
            release.set()
            await task

    def test_startup_configuration_is_snapshotted_and_invalid_cli_creates_no_db(self):
        import os
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        server = self.configured(size=2, timeout=1000)
        self.assertEqual(server._execution_read_queue.capacity, 2)
        self.assertEqual(server._execution_read_queue.timeout, 1.0)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "absent" / "memory.db"
            for module in ("adapters.palimpsest_mcp", "adapters.palimpsest_mcp_http"):
                result = subprocess.run(
                    [sys.executable, "-m", module, "--db", str(path), "--help"],
                    env=dict(
                        os.environ,
                        PALIMPSEST_MCP_EXECUTION_READ_QUEUE="SENSITIVE-queue-fixture",
                        PYTHONPATH=".",
                    ),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("invalid MCP read queue limits", result.stderr)
                self.assertNotIn("SENSITIVE", result.stderr)
                self.assertFalse(path.parent.exists())

    async def test_prestart_cancel_with_queue_releases_both_slots(self):
        from adapters.mcp_execution import ReadQueue, offload

        shared, lane = threading.BoundedSemaphore(1), threading.BoundedSemaphore(1)
        queue = ReadQueue(2, 1000)
        entered = asyncio.Event()
        pending, calls = [], []

        async def delayed(fn, **kwargs):
            pending.append(fn)
            entered.set()
            await asyncio.Event().wait()

        wrapped = offload(lambda: calls.append(True), shared, lane, queue, True)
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
        self.assertEqual(len(queue._pending), 0)

    async def test_notification_fault_preserves_completed_result_and_bounded_refusal(
        self,
    ):
        from mcp.server.fastmcp.exceptions import ToolError

        server = self.configured(timeout=100)
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_health(value: int) -> dict:
            calls.append(value)
            if value == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return {"value": value}

        first = asyncio.create_task(server.call_tool("memory_health", {"value": 1}))
        second = None
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            second = asyncio.create_task(
                server.call_tool("memory_health", {"value": 2})
            )
            await asyncio.sleep(0)
            with patch(
                "adapters.mcp_execution.anyio.from_thread.run_sync",
                side_effect=RuntimeError("synthetic closed loop"),
            ):
                release.set()
                response = await asyncio.wait_for(first, 3)
            self.assertIn('"value":1', str(response).replace(" ", ""))
            with self.assertRaisesRegex(ToolError, "read not admitted; caller may retry"):
                await asyncio.wait_for(second, 2)
            self.assertEqual(calls, [1])
            await server.call_tool("memory_health", {"value": 3})
            self.assertEqual(calls, [1, 3])
        finally:
            release.set()
            await asyncio.gather(
                first, *([second] if second else []), return_exceptions=True
            )

    async def test_queued_read_runs_once_after_capacity_is_released(self):
        server = self.configured()
        entered, release = threading.Event(), threading.Event()
        calls = []

        @server.tool()
        def memory_health(value: int) -> dict:
            calls.append(value)
            if value == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return {"value": value}

        first = asyncio.create_task(server.call_tool("memory_health", {"value": 1}))
        second = None
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            second = asyncio.create_task(
                server.call_tool("memory_health", {"value": 2})
            )
            await asyncio.sleep(0)
            self.assertFalse(
                second.done(), "configured read queue must wait, not refuse"
            )
            self.assertEqual(calls, [1])
            release.set()
            response = await asyncio.wait_for(second, 3)
            self.assertIn('"value":2', str(response).replace(" ", ""))
            self.assertEqual(calls, [1, 2])
        finally:
            release.set()
            await asyncio.gather(
                first, *([second] if second else []), return_exceptions=True
            )


class McpReadQueueProtocolTests(unittest.IsolatedAsyncioTestCase):
    from tests import test_mcp_body_admission as fixtures

    setUp = fixtures.McpBodyAdmissionTests.setUp

    async def test_authenticated_bsc_fifo_recovery_preserves_citations_and_scope(self):
        import json

        import httpx

        from adapters import palimpsest_mcp_http as transport
        from tests.retention_fixtures import remember_verified

        server = McpReadQueueTests.configured(self, timeout=3000)
        with self.service.store.read_connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
        remember_verified(
            self.service.store, "Cedar | next action | Review backup", "fixture"
        )
        remember_verified(
            self.service.store, "Cedar | step:1 | Review backup", "fixture"
        )
        server.add_tool(adapter.memory_bsc_association_recall)
        server.add_tool(adapter.memory_bsc_sequence_recall)

        @server.tool()
        def memory_health() -> dict:
            return adapter.get_service().dispatch("health", {})

        @server.tool()
        def memory_remember(content: str, source: str, request_id: str) -> dict:
            return adapter.get_service().dispatch(
                "remember",
                {"content": content, "source": source, "request_id": request_id},
            )

        entered, release = threading.Event(), threading.Event()
        original_dispatch = self.service.dispatch
        dispatched = []

        def dispatch(operation, args, **kwargs):
            dispatched.append((operation, kwargs["principal"].agent))
            if operation == "health":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return original_dispatch(operation, args, **kwargs)

        def call(name, arguments):
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }

        def parsed(response):
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()["result"]
            self.assertFalse(result.get("isError", False), response.text)
            return json.loads(result["content"][0]["text"])

        association = call(
            "memory_bsc_association_recall",
            {"subject": "Cedar", "relation": "next action"},
        )
        sequence = call("memory_bsc_sequence_recall", {"episode": "Cedar"})
        write = call(
            "memory_remember",
            {
                "content": "Synthetic unrelated write",
                "source": "fixture",
                "request_id": "queued-write-replay",
            },
        )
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
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "clientInfo": {"name": "queue-fixture", "version": "1"},
                            },
                        }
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
                        "memory_bsc_sequence_recall",
                        {t["name"] for t in listed.json()["result"]["tools"]},
                    )
                    committed = parsed(await post(write))
                    baseline = [
                        parsed(await post(payload))
                        for payload in (association, sequence)
                    ]
                    for result in baseline:
                        self.assertEqual(len(result["results"]), 1)
                        row = result["results"][0]
                        self.assertEqual(row["value"], "Review backup")
                        self.assertEqual(row["citation"]["revision_id"], row["id"])
                    with patch.object(self.service, "dispatch", side_effect=dispatch):
                        held = asyncio.create_task(post(call("memory_health", {})))
                        tasks = []
                        try:
                            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                            queue = server._execution_read_queue
                            original_acquire = queue.acquire
                            queued = asyncio.Event()

                            async def observe(*args, **kwargs):
                                queued.set()
                                return await original_acquire(*args, **kwargs)

                            with patch.object(queue, "acquire", side_effect=observe):
                                for payload in (association, sequence):
                                    queued.clear()
                                    tasks.append(asyncio.create_task(post(payload)))
                                    await asyncio.wait_for(queued.wait(), 3)
                                    self.assertFalse(tasks[-1].done())
                                self.assertEqual(len(queue._pending), 2)
                                self.assertEqual(dispatched, [("health", "writer")])
                                excess = await post(association)
                                self.assertTrue(excess.json()["result"]["isError"])
                                self.assertIn(
                                    "read not admitted; caller may retry; no tool invocation",
                                    excess.text,
                                )
                                self.assertNotIn("Cedar", excess.text)
                                self.assertEqual(
                                    (await post(association, {})).status_code, 401
                                )
                                self.assertEqual(
                                    (
                                        await post(
                                            association,
                                            {
                                                **self.headers,
                                                "X-Palimpsest-Workspace": "foreign",
                                            },
                                        )
                                    ).status_code,
                                    403,
                                )
                                self.assertEqual(parsed(await post(write)), committed)
                                self.assertEqual(len(queue._pending), 2)
                                release.set()
                                await asyncio.wait_for(held, 3)
                                actual = [
                                    parsed(response)
                                    for response in await asyncio.wait_for(
                                        asyncio.gather(*tasks), 3
                                    )
                                ]
                                self.assertEqual(actual, baseline)
                                self.assertEqual(
                                    [op for op, _ in dispatched],
                                    [
                                        "health",
                                        "remember",
                                        "bsc_association_recall",
                                        "bsc_sequence_recall",
                                    ],
                                )
                                self.assertEqual(
                                    {actor for _, actor in dispatched}, {"writer"}
                                )
                                self.assertEqual(len(queue._pending), 0)
                                self.observations = {
                                    "queue_capacity": 2,
                                    "active_read_workers": 1,
                                    "queued_reads": 2,
                                    "overflow_invocations": 0,
                                    "fifo_operations": [
                                        "bsc_association_recall",
                                        "bsc_sequence_recall",
                                    ],
                                    "full_response_equal": [
                                        a == b
                                        for a, b in zip(actual, baseline, strict=True)
                                    ],
                                    "positive_citations": len(actual),
                                    "unauthenticated_status": 401,
                                    "forged_scope_status": 403,
                                    "write_replay_equal": True,
                                }
                        finally:
                            release.set()
                            await asyncio.gather(held, *tasks, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
