"""MCP HTTP admission, real authenticated ASGI protocol and cancellation."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx

from adapters import palimpsest_mcp as mcp
from adapters import palimpsest_mcp_http as transport
from evaluation.offline import ACTOR, fixture_service, isolated_environment


class McpHttpAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())
        for obj, name in ((mcp, "_service"), (mcp.mcp, "_session_manager")):
            self.stack.enter_context(patch.object(obj, name, None))
        self.stack.enter_context(
            patch.object(mcp.mcp.settings, "stateless_http", False)
        )
        self.stack.enter_context(patch.object(mcp.mcp.settings, "json_response", False))
        self.service.security.provision(
            "reader", "synthetic", ACTOR.workspace, "agent", token="synthetic-reader"
        )
        self.headers = {
            "Authorization": "Bearer synthetic-reader",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

    def document(self, method="initialize", params=None):
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params
            if params is not None
            else {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "synthetic-admission", "version": "1"},
            },
        }

    def test_uvicorn_listener_uses_configured_concurrency_ceiling(self):
        from adapters.palimpsest_mcp_http import create_uvicorn_server

        app = transport.create_app(self.service, max_requests=7)
        server = create_uvicorn_server(app, host="127.0.0.1", port=0, max_requests=7)
        # The listener itself is bounded to max_requests + 1 sockets. Uvicorn
        # also counts active ASGI work, so its overload threshold leaves one
        # extra slot for the active request behind an idle keep-alive socket.
        self.assertEqual(server.config.limit_concurrency, 9)
        self.assertEqual(server.config.http.__name__, "BoundedHTTPProtocol")

    def test_default_ceiling_refuses_before_consuming_overflow_body(self):
        async def exercise():
            app = transport.create_app(self.service)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    entered = 0
                    all_entered = asyncio.Event()
                    release = asyncio.Event()
                    overflow_reads = []

                    async def held_body():
                        nonlocal entered
                        entered += 1
                        if entered == 32:
                            all_entered.set()
                        yield b"{"
                        await release.wait()
                        yield b"}"

                    async def overflow_body():
                        overflow_reads.append(True)
                        yield json.dumps(self.document()).encode()

                    tasks = [
                        asyncio.create_task(
                            client.post(
                                "/mcp", headers=self.headers, content=held_body()
                            )
                        )
                        for _ in range(32)
                    ]
                    try:
                        await asyncio.wait_for(all_entered.wait(), 10)
                        with patch.object(
                            self.service, "dispatch", wraps=self.service.dispatch
                        ) as dispatch:
                            response = await client.post(
                                "/mcp", headers=self.headers, content=overflow_body()
                            )
                            self.assertEqual(response.status_code, 503, response.text)
                            self.assertEqual(
                                response.json(),
                                {
                                    "error": {
                                        "code": "overloaded",
                                        "message": "request not admitted",
                                    }
                                },
                            )
                            self.assertEqual(overflow_reads, [])
                            dispatch.assert_not_called()
                    finally:
                        for task in tasks:
                            task.cancel()
                        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
                        self.assertEqual(len(outcomes), 32)
                        self.assertTrue(
                            all(
                                isinstance(value, asyncio.CancelledError)
                                for value in outcomes
                            ),
                            outcomes,
                        )
                    recovered = await client.post(
                        "/mcp", headers=self.headers, json=self.document()
                    )
                    self.assertEqual(recovered.status_code, 200, recovered.text)
                    self.assertIn("serverInfo", recovered.json()["result"])

        asyncio.run(exercise())

    def test_cli_exposes_shared_request_limit(self):
        result = subprocess.run(
            [sys.executable, "-m", "adapters.palimpsest_mcp_http", "--help"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--max-requests", result.stdout)

    def test_configured_limit_preserves_protocol_auth_and_no_write_retry(self):
        async def exercise():
            app = transport.create_app(self.service, max_requests=1)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    entered = asyncio.Event()
                    release = asyncio.Event()

                    async def held_body():
                        entered.set()
                        yield b"{"
                        await release.wait()
                        yield b"}"

                    task = asyncio.create_task(
                        client.post("/mcp", headers=self.headers, content=held_body())
                    )
                    try:
                        await asyncio.wait_for(entered.wait(), 10)
                        for headers in (
                            self.headers,
                            {**self.headers, "Authorization": "Bearer invalid"},
                        ):
                            with patch.object(
                                self.service, "dispatch", wraps=self.service.dispatch
                            ) as dispatch:
                                response = await client.post(
                                    "/mcp",
                                    headers=headers,
                                    json=self.document(
                                        "tools/call",
                                        {
                                            "name": "memory_remember",
                                            "arguments": {
                                                "content": "MUTATION_SENTINEL",
                                                "source": "synthetic",
                                            },
                                        },
                                    ),
                                )
                                self.assertEqual(
                                    response.status_code, 503, response.text
                                )
                                self.assertNotIn("SENTINEL", response.text)
                                dispatch.assert_not_called()
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    for headers, expected in (
                        ({}, 401),
                        ({**self.headers, "X-Palimpsest-Workspace": "forged"}, 403),
                    ):
                        denied = await client.post(
                            "/mcp", headers=headers, json=self.document()
                        )
                        self.assertEqual(denied.status_code, expected)
                    for document in (
                        self.document(),
                        self.document("tools/list", {}),
                        self.document(
                            "tools/call", {"name": "memory_health", "arguments": {}}
                        ),
                    ):
                        response = await client.post(
                            "/mcp", headers=self.headers, json=document
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        result = response.json()["result"]
                        self.assertFalse(result.get("isError", False), response.text)
                        if document["method"] == "tools/list":
                            self.assertIn(
                                "memory_health",
                                {tool["name"] for tool in result["tools"]},
                            )
                        if document["method"] == "tools/call":
                            health = json.loads(result["content"][0]["text"])
                            self.assertIsInstance(health, dict)
                    with self.service.store._connection() as db:
                        self.assertEqual(
                            db.execute("SELECT count(*) FROM memories").fetchone()[0], 0
                        )

        asyncio.run(exercise())

    def test_invalid_limits_refuse_before_app_or_sqlite_creation(self):
        for value in (0, -1, 257, True, None, 1.5, "1", 10**1000):
            with self.subTest(value=repr(value)[:30]):
                with patch.object(mcp.mcp, "streamable_http_app") as factory:
                    with self.assertRaisesRegex(
                        ValueError, "max_requests must be an integer from 1 to 256"
                    ):
                        transport.create_app(self.service, max_requests=value)
                    factory.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            for value in ("0", "-1", "257", "1.5"):
                db = Path(directory) / "absent" / "memory.sqlite3"
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "adapters.palimpsest_mcp_http",
                        "--db",
                        str(db),
                        "--max-requests",
                        value,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    env={**os.environ, "PYTHONPATH": "."},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("max", result.stderr)
                self.assertFalse(db.parent.exists())


class McpHttpSocketTests(unittest.TestCase):
    # A separate loopback-only fixture: offline ASGI fixtures deliberately block sockets.
    document = McpHttpAdmissionTests.document

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("PALIMPSEST_", "REMOTE_GPU_", "LANGFUSE_"))
        }
        clean.update(
            PALIMPSEST_EMBEDDING_ENABLED="0",
            PALIMPSEST_MEMORY_BACKEND="deterministic",
            PALIMPSEST_LANGFUSE_ENABLED="0",
            LANGFUSE_ENABLED="0",
        )
        self.stack.enter_context(patch.dict(os.environ, clean, clear=True))
        self.service = self.stack.enter_context(fixture_service())
        self.service.security.provision(
            "reader", "synthetic", ACTOR.workspace, "agent", token="synthetic-reader"
        )
        self.headers = {
            "Authorization": "Bearer synthetic-reader",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

    def test_real_cli_socket_saturation_disconnect_and_recovery(self):
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        with tempfile.TemporaryFile(mode="w+b") as log:
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "adapters.palimpsest_mcp_http",
                    "--db",
                    str(self.service.store._path),
                    "--namespace",
                    self.service.store.namespace,
                    "--workspace",
                    ACTOR.workspace,
                    "--port",
                    str(port),
                    "--max-requests",
                    "1",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                url = f"http://127.0.0.1:{port}/mcp"
                with httpx.Client(timeout=3, trust_env=False) as client:
                    deadline = time.monotonic() + 10
                    while True:
                        self.assertIsNone(child.poll(), "synthetic CLI server exited")
                        try:
                            ready = client.post(
                                url,
                                headers={**self.headers, "Connection": "close"},
                                json=self.document(),
                            )
                        except httpx.ConnectError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.02)
                            continue
                        self.assertEqual(ready.status_code, 200, ready.text)
                        break
                    with socket.create_connection(
                        ("127.0.0.1", port), timeout=3
                    ) as held:
                        held.sendall(
                            (
                                "POST /mcp HTTP/1.1\r\nHost: localhost\r\n"
                                "Authorization: Bearer synthetic-reader\r\n"
                                "Content-Type: application/json\r\n"
                                "Accept: application/json, text/event-stream\r\n"
                                "Content-Length: 1000\r\n"
                                "Expect: 100-continue\r\n\r\n"
                            ).encode("ascii")
                        )
                        # Uvicorn sends Continue only when the authenticated body
                        # reader is reached, after shared admission. Do not race
                        # newly accepted sockets against keep-alive probe traffic.
                        acknowledgement = bytearray()
                        while not acknowledgement.endswith(b"\r\n\r\n"):
                            octet = held.recv(1)
                            self.assertTrue(
                                octet, "held request closed before admission"
                            )
                            acknowledgement.extend(octet)
                            self.assertLessEqual(len(acknowledgement), 4096)
                        self.assertEqual(
                            bytes(acknowledgement), b"HTTP/1.1 100 Continue\r\n\r\n"
                        )
                        held.sendall(b"{")
                        refused = client.post(
                            url,
                            headers={**self.headers, "Connection": "close"},
                            json=self.document(),
                        )
                        self.assertEqual(refused.status_code, 503, refused.text)
                        self.assertEqual(
                            refused.json(),
                            {
                                "error": {
                                    "code": "overloaded",
                                    "message": "request not admitted",
                                }
                            },
                        )
                        self.assertNotIn("synthetic-reader", refused.text)
                        self.assertNotIn("synthetic", refused.text)
                    deadline = time.monotonic() + 5
                    while True:
                        recovered = client.post(
                            url,
                            headers={**self.headers, "Connection": "close"},
                            json=self.document(),
                        )
                        if recovered.status_code == 200:
                            break
                        self.assertEqual(recovered.status_code, 503, recovered.text)
                        self.assertLess(time.monotonic(), deadline)
                    self.assertIn("serverInfo", recovered.json()["result"])
                    self.assertEqual(
                        client.post(url, headers={"Connection": "close"}, json={}).status_code,
                        401,
                    )
            finally:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
                log.seek(0)
                diagnostics = log.read().decode("utf-8", "replace")
                self.assertNotIn("Exception in ASGI application", diagnostics)
                self.assertNotIn("Traceback (most recent call last)", diagnostics)

    def test_real_cli_caps_idle_connections_before_http_request(self):
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        with tempfile.TemporaryFile(mode="w+b") as log:
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "adapters.palimpsest_mcp_http",
                    "--db",
                    str(self.service.store._path),
                    "--namespace",
                    self.service.store.namespace,
                    "--workspace",
                    ACTOR.workspace,
                    "--port",
                    str(port),
                    "--max-requests",
                    "1",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            peers = []
            try:
                url = f"http://127.0.0.1:{port}/mcp"
                with httpx.Client(timeout=3, trust_env=False) as client:
                    deadline = time.monotonic() + 10
                    while True:
                        self.assertIsNone(child.poll(), "synthetic CLI server exited")
                        try:
                            ready = client.post(
                                url,
                                headers={**self.headers, "Connection": "close"},
                                json=self.document(),
                            )
                        except httpx.ConnectError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.02)
                            continue
                        self.assertEqual(ready.status_code, 200, ready.text)
                        break

                    for _ in range(3):
                        peer = socket.create_connection(("127.0.0.1", port), timeout=3)
                        peer.settimeout(0.1)
                        peers.append(peer)

                    closed = set()
                    deadline = time.monotonic() + 3
                    while len(closed) < 1 and time.monotonic() < deadline:
                        for index, peer in enumerate(peers):
                            if index in closed:
                                continue
                            try:
                                if peer.recv(1) == b"":
                                    closed.add(index)
                            except TimeoutError:
                                pass
                            except OSError:
                                closed.add(index)
                    self.assertEqual(len(closed), 1, "listener did not close excess idle peer")
                    self.assertEqual(len(peers) - len(closed), 2)
                    for peer in peers:
                        peer.close()
                    peers.clear()

                    recovered = client.post(
                        url,
                        headers={**self.headers, "Connection": "close"},
                        json=self.document(),
                    )
                    self.assertEqual(recovered.status_code, 200, recovered.text)
            finally:
                for peer in peers:
                    peer.close()
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
                log.seek(0)
                diagnostics = log.read().decode("utf-8", "replace")
                self.assertNotIn("Exception in ASGI application", diagnostics)
                self.assertNotIn("Traceback (most recent call last)", diagnostics)


class McpAdmissionLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_exceptions_and_failed_response_sends_return_capacity(self):
        from adapters.mcp_http_admission import McpHttpAdmissionMiddleware

        for fault in (RuntimeError("synthetic producer"), asyncio.CancelledError()):
            calls = []

            async def app(scope, receive, send, calls=calls, fault=fault):
                calls.append(scope["type"])
                if len(calls) == 1:
                    raise fault
                await send({"type": "http.response.start", "status": 200})

            middleware = McpHttpAdmissionMiddleware(app, max_requests=1)

            async def unused():
                raise AssertionError("body must not be read")

            sent = []

            async def send(message, sent=sent):
                sent.append(message)

            with self.assertRaises(type(fault)):
                await middleware({"type": "http"}, unused, send)
            await middleware({"type": "http"}, unused, send)
            self.assertEqual(sent, [{"type": "http.response.start", "status": 200}])

        async def response(scope, receive, send):
            await send({"type": "http.response.start", "status": 200})

        middleware = McpHttpAdmissionMiddleware(response, max_requests=1)

        async def broken_send(message):
            raise OSError("synthetic disconnect")

        with self.assertRaises(OSError):
            await middleware({"type": "http"}, unused, broken_send)
        await middleware({"type": "http"}, unused, send)
        self.assertEqual(sent[-1]["status"], 200)

    async def test_lifespan_bypasses_capacity_and_instances_do_not_share_slots(self):
        from adapters.mcp_http_admission import McpHttpAdmissionMiddleware

        entered = asyncio.Event()
        release = asyncio.Event()
        observed = []

        async def app(scope, receive, send):
            observed.append(scope["type"])
            if scope.get("hold"):
                entered.set()
                await release.wait()

        first = McpHttpAdmissionMiddleware(app, max_requests=1)
        second = McpHttpAdmissionMiddleware(app, max_requests=1)

        async def unused(*args):
            raise AssertionError("no IO expected")

        task = asyncio.create_task(
            first({"type": "http", "hold": True}, unused, unused)
        )
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await first({"type": "lifespan"}, unused, unused)
            await second({"type": "http"}, unused, unused)
            self.assertEqual(observed, ["http", "lifespan", "http"])
        finally:
            release.set()
            await task
