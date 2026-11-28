"""Canonical MCP execution lanes retain independent nonwaiting capacity."""

import asyncio
import threading
import unittest
from unittest.mock import patch

import httpx
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from adapters import palimpsest_mcp as adapter
from adapters import palimpsest_mcp_http as transport
from tests import test_mcp_body_admission as fixtures


class McpExecutionLaneTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.McpBodyAdmissionTests.setUp

    async def test_canonical_write_lane_refuses_fifth_and_keeps_read_capacity(self):
        server = adapter.StrictFastMCP("lane-fixture")
        entered, release = threading.Event(), threading.Event()
        lock = threading.Lock()
        count = 0
        overflow = []

        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def memory_remember() -> dict:
            nonlocal count
            with lock:
                count += 1
                if count == 4:
                    entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic release deadline")
            return {"ok": True}

        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def memory_forget() -> dict:
            overflow.append(True)
            return {"ok": True}

        @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
        def memory_health() -> dict:
            return {"ok": True}

        tasks = [
            asyncio.create_task(server.call_tool("memory_remember", {}))
            for _ in range(4)
        ]
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            for _ in range(40):
                with self.assertRaisesRegex(
                    ToolError, "execution not admitted; no tool invocation"
                ):
                    await server.call_tool("memory_forget", {})
            self.assertEqual(overflow, [])
            self.assertIn("true", str(await server.call_tool("memory_health", {})))
        finally:
            release.set()
            await asyncio.gather(*tasks)
        await server.call_tool("memory_forget", {})
        self.assertEqual(overflow, [True])

    async def test_read_lane_refuses_seventeenth_and_compound_ignores_annotations(self):
        server = adapter.StrictFastMCP("read-lane-fixture")
        entered, release = threading.Event(), threading.Event()
        lock = threading.Lock()
        count = 0
        overflow = []

        @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
        def memory_health() -> dict:
            nonlocal count
            with lock:
                count += 1
                if count == 16:
                    entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic release deadline")
            return {"ok": True}

        def compound() -> dict:
            overflow.append(True)
            return {"ok": True}

        server.add_tool(
            compound,
            "memory_canary_status",
            annotations=ToolAnnotations(readOnlyHint=False),
        )

        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def semantic_candidate_reject() -> dict:
            return {"ok": True}

        tasks = [
            asyncio.create_task(server.call_tool("memory_health", {}))
            for _ in range(16)
        ]
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            with self.assertRaisesRegex(
                ToolError, "read not admitted; caller may retry"
            ):
                await server.call_tool("memory_canary_status", {})
            self.assertEqual(overflow, [])
            self.assertIn(
                "true", str(await server.call_tool("semantic_candidate_reject", {}))
            )
        finally:
            release.set()
            await asyncio.gather(*tasks)
        await server.call_tool("memory_canary_status", {})
        self.assertEqual(overflow, [True])

    async def test_only_canonical_read_refusals_advertise_retry_safety(self):
        server = adapter.StrictFastMCP("read-overload-advice-fixture")
        server._execution_reads = threading.BoundedSemaphore(1)
        server._execution_writes = threading.BoundedSemaphore(1)
        invoked = []

        @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
        def memory_health() -> dict:
            invoked.append("read")
            return {"ok": True}

        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def memory_remember() -> dict:
            invoked.append("write")
            return {"ok": True}

        self.assertTrue(server._execution_reads.acquire(blocking=False))
        try:
            with self.assertRaises(ToolError) as caught:
                await server.call_tool("memory_health", {})
        finally:
            server._execution_reads.release()
        self.assertEqual(
            str(caught.exception),
            "Error executing tool memory_health: read not admitted; caller may retry; no tool invocation",
        )
        self.assertEqual(invoked, [])

        self.assertTrue(server._execution_writes.acquire(blocking=False))
        try:
            with self.assertRaises(ToolError) as caught:
                await server.call_tool("memory_remember", {})
        finally:
            server._execution_writes.release()
        self.assertEqual(
            str(caught.exception),
            "Error executing tool memory_remember: execution not admitted; no tool invocation",
        )
        self.assertEqual(invoked, [])

    async def test_cancelled_canonical_worker_holds_lane_until_real_completion(self):
        server = adapter.StrictFastMCP("cancel-lane-fixture")
        server._execution_writes = threading.BoundedSemaphore(1)
        entered, release, finished = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        calls = []

        @server.tool()
        def memory_remember() -> dict:
            entered.set()
            try:
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
                return {"ok": True}
            finally:
                finished.set()

        @server.tool()
        def memory_forget() -> dict:
            calls.append(True)
            return {"ok": True}

        task = asyncio.create_task(server.call_tool("memory_remember", {}))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaisesRegex(ToolError, "execution not admitted"):
                await server.call_tool("memory_forget", {})
            self.assertEqual(calls, [])
        finally:
            release.set()
            self.assertTrue(await asyncio.to_thread(finished.wait, 3))
        await server.call_tool("memory_forget", {})
        self.assertEqual(calls, [True])
        self.assertTrue(server._execution_slots.acquire(blocking=False))
        server._execution_slots.release()

    async def test_prestart_cancel_and_exception_release_both_quotas(self):
        from adapters.mcp_execution import offload

        shared, lane = threading.BoundedSemaphore(1), threading.BoundedSemaphore(1)
        entered = asyncio.Event()
        pending, calls = [], []

        async def delayed(fn, **kwargs):
            pending.append(fn)
            entered.set()
            await asyncio.Event().wait()

        wrapped = offload(lambda: calls.append(True), shared, lane)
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

        def refusing():
            raise ValueError("synthetic original refusal")

        with self.assertRaisesRegex(ValueError, "synthetic original refusal"):
            await offload(refusing, shared, lane)()
        for slots in (shared, lane):
            self.assertTrue(slots.acquire(blocking=False))
            slots.release()

    async def _protocol_saturation(self, operation, width):
        service = self.service
        with service.store.read_connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
        app = transport.create_app(service)
        entered, release = threading.Event(), threading.Event()
        lock = threading.Lock()
        count = 0
        original = service.dispatch
        owners = []

        def dispatch(name, args, **kwargs):
            nonlocal count
            if name == operation:
                with lock:
                    count += 1
                    owners.append(kwargs["principal"].agent)
                    if count == width:
                        entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic release deadline")
            return original(name, args, **kwargs)

        def document(name, arguments):
            return {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }

        def write(index):
            return document(
                "memory_remember",
                {
                    "content": "Synthetic lane evidence",
                    "source": "fixture",
                    "request_id": "lane-write-" + str(index),
                },
            )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000"
            ) as client:
                with patch.object(service, "dispatch", side_effect=dispatch):
                    payloads = [
                        write(i)
                        if operation == "remember"
                        else document("memory_health", {})
                        for i in range(width)
                    ]
                    tasks = [
                        asyncio.create_task(
                            client.post("/mcp", headers=self.headers, json=p)
                        )
                        for p in payloads
                    ]
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                        excess = await client.post(
                            "/mcp",
                            headers=self.headers,
                            json=write(width)
                            if operation == "remember"
                            else document("memory_health", {}),
                        )
                        self.assertEqual(excess.status_code, 200, excess.text)
                        self.assertTrue(excess.json()["result"]["isError"], excess.text)
                        refusal = (
                            "execution not admitted; no tool invocation"
                            if operation == "remember"
                            else "read not admitted; caller may retry; no tool invocation"
                        )
                        self.assertIn(refusal, excess.text)
                        self.assertEqual(count, width)
                        opposite = (
                            document("memory_health", {})
                            if operation == "remember"
                            else write(width)
                        )
                        opposite_response = await client.post(
                            "/mcp", headers=self.headers, json=opposite
                        )
                        self.assertFalse(
                            opposite_response.json()["result"].get("isError", False),
                            opposite_response.text,
                        )
                        self.assertEqual(
                            (await client.post("/mcp", json=opposite)).status_code, 401
                        )
                        forged = {**self.headers, "X-Palimpsest-Workspace": "foreign"}
                        self.assertEqual(
                            (
                                await client.post("/mcp", headers=forged, json=opposite)
                            ).status_code,
                            403,
                        )
                    finally:
                        release.set()
                        responses = await asyncio.gather(*tasks)
                    for response in responses:
                        self.assertFalse(
                            response.json()["result"].get("isError", False),
                            response.text,
                        )
                    self.assertEqual(len(set(owners)), 1)
                    payload = payloads[0] if operation == "remember" else write(width)
                    replay = await client.post(
                        "/mcp", headers=self.headers, json=payload
                    )
                    first = (
                        responses[0] if operation == "remember" else opposite_response
                    )
                    self.assertEqual(replay.json()["result"], first.json()["result"])
                    with service.store.read_connection() as db:
                        self.assertEqual(
                            db.execute("SELECT count(*) FROM memories").fetchone()[0],
                            width if operation == "remember" else 1,
                        )
                    recovery = await client.post(
                        "/mcp", headers=self.headers, json=document("memory_health", {})
                    )
                    self.assertFalse(
                        recovery.json()["result"].get("isError", False), recovery.text
                    )

    async def test_authenticated_write_saturation_keeps_actual_health_and_replay(self):
        await self._protocol_saturation("remember", 4)

    async def test_authenticated_read_saturation_keeps_actual_write_and_replay(self):
        await self._protocol_saturation("health", 16)

    async def _aggregate_shared_ceiling_spans_read_write_and_principals(self):
        """The configured aggregate worker cap survives mixed-principal load."""
        service = self.service
        service.security.provision(
            "second-writer",
            "synthetic",
            service.store.workspace,
            "read-write",
            token="synthetic-second-writer",
        )
        headers = (
            self.headers,
            {**self.headers, "Authorization": "Bearer synthetic-second-writer"},
        )
        app = transport.create_app(service, max_requests=8, max_body_bytes=2048)
        release = threading.Event()
        reached_ceiling = threading.Event()
        all_finished = threading.Event()
        lock = threading.Lock()
        active = reads = writes = peak_active = peak_threads = 0
        owners = set()
        original = service.dispatch

        def dispatch(operation, args, **kwargs):
            nonlocal active, reads, writes, peak_active, peak_threads
            with lock:
                active += 1
                reads += operation == "health"
                writes += operation == "remember"
                peak_active = max(peak_active, active)
                peak_threads = max(
                    peak_threads,
                    sum(
                        thread.name == "AnyIO worker thread"
                        for thread in threading.enumerate()
                    ),
                )
                owners.add(kwargs["principal"].agent)
                if active == 5:
                    reached_ceiling.set()
            try:
                if not release.wait(5):
                    raise TimeoutError("synthetic aggregate release deadline")
                return original(operation, args, **kwargs)
            finally:
                with lock:
                    active -= 1
                    reads -= operation == "health"
                    writes -= operation == "remember"
                    if active == 0:
                        all_finished.set()

        def call(operation, index):
            arguments = (
                {
                    "content": f"Private synthetic row {index}",
                    "source": "fixture",
                    "request_id": f"aggregate-{index}",
                }
                if operation == "remember"
                else {}
            )
            return {
                "jsonrpc": "2.0",
                "id": index,
                "method": "tools/call",
                "params": {"name": f"memory_{operation}", "arguments": arguments},
            }

        async def exercise():
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    async def post(operation, index, principal=None):
                        if principal is None:
                            principal = index % 2
                        return await client.post(
                            "/mcp",
                            headers=headers[principal],
                            json=call(operation, index),
                        )

                    with patch.object(service, "dispatch", side_effect=dispatch):
                        requests = [
                            ("health", 1),
                            ("health", 2),
                            ("health", 3),
                            ("remember", 4),
                            ("remember", 5),
                        ]
                        active_tasks = [
                            asyncio.create_task(post(operation, index))
                            for operation, index in requests
                        ]
                        try:
                            self.assertTrue(
                                await asyncio.to_thread(reached_ceiling.wait, 3)
                            )
                            self.assertEqual((active, reads, writes), (5, 3, 2))
                            self.assertEqual(peak_active, 5)
                            self.assertLessEqual(peak_threads, 5)

                            over_read = await post("health", 6, principal=1)
                            over_write = await post("remember", 7, principal=0)
                            self.assertTrue(
                                over_read.json()["result"]["isError"], over_read.text
                            )
                            self.assertTrue(
                                over_write.json()["result"]["isError"], over_write.text
                            )
                            self.assertIn(
                                "read not admitted; caller may retry; no tool invocation",
                                over_read.text,
                            )
                            self.assertIn(
                                "execution not admitted; no tool invocation",
                                over_write.text,
                            )
                            private_values = (
                                "Private synthetic row",
                                "synthetic-writer",
                                "synthetic-second-writer",
                            )
                            self.assertFalse(
                                any(value in over_read.text + over_write.text for value in private_values)
                            )
                            self.assertEqual((active, reads, writes), (5, 3, 2))

                            # Cancellation only drops the read response waiter;
                            # the admitted worker retains its shared/read slots.
                            active_tasks[0].cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await active_tasks[0]
                            self.assertEqual((active, reads, writes), (5, 3, 2))
                            still_full = await post("health", 8, principal=0)
                            self.assertTrue(still_full.json()["result"]["isError"])
                            self.assertEqual((active, reads, writes), (5, 3, 2))
                        finally:
                            release.set()
                            outcomes = await asyncio.gather(
                                *active_tasks, return_exceptions=True
                            )

                    responses = [
                        result
                        for index, result in enumerate(outcomes)
                        if index != 0
                    ]
                    self.assertTrue(
                        all(
                            response.status_code == 200
                            and not response.json()["result"].get("isError", False)
                            for response in responses
                        ),
                        responses,
                    )
                    self.assertTrue(await asyncio.to_thread(all_finished.wait, 3))
                    self.assertEqual(owners, {"writer", "second-writer"})
                    self.assertEqual((active, reads, writes), (0, 0, 0))
                    with service.store.read_connection() as db:
                        self.assertEqual(
                            db.execute("SELECT count(*) FROM memories").fetchone()[0],
                            2,
                        )
                    recovered = await post("health", 9)
                    self.assertFalse(
                        recovered.json()["result"].get("isError", False),
                        recovered.text,
                    )

        await exercise()


if __name__ == "__main__":
    unittest.main()
