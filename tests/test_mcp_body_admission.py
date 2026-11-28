"""Authenticated MCP body admission through the actual ASGI protocol."""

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


class McpBodyAdmissionTests(unittest.TestCase):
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
            "writer",
            "synthetic",
            ACTOR.workspace,
            "read-write",
            token="synthetic-writer",
        )
        self.headers = {
            "Authorization": "Bearer synthetic-writer",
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
                "clientInfo": {"name": "synthetic-body-bound", "version": "1"},
            },
        }

    def test_default_limit_rejects_valid_oversized_json_before_protocol_parsing(self):
        async def exercise():
            app = transport.create_app(self.service)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    content = json.dumps(self.document()).encode() + b" " * 1048576
                    response = await client.post(
                        "/mcp", headers=self.headers, content=content
                    )
                    self.assertEqual(response.status_code, 413, response.text[:200])
                    self.assertEqual(
                        response.json(),
                        {
                            "error": {
                                "code": "body_too_large",
                                "message": "request body exceeds limit",
                            }
                        },
                    )
                    recovered = await client.post(
                        "/mcp", headers=self.headers, json=self.document()
                    )
                    self.assertEqual(recovered.status_code, 200, recovered.text)
                    self.assertIn("serverInfo", recovered.json()["result"])

        asyncio.run(exercise())

    def test_cli_exposes_body_byte_limit_before_creating_sqlite(self):
        help_result = subprocess.run(
            [sys.executable, "-m", "adapters.palimpsest_mcp_http", "--help"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--max-body-bytes", help_result.stdout)
        with tempfile.TemporaryDirectory() as directory:
            for value in ("0", "-1", "16777217", "1.5"):
                db = Path(directory) / "absent" / "memory.sqlite3"
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "adapters.palimpsest_mcp_http",
                        "--db",
                        str(db),
                        "--max-body-bytes",
                        value,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    env={**os.environ, "PYTHONPATH": "."},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(
                    "max-body-bytes" if value == "1.5" else "max_body_bytes",
                    result.stderr,
                )
                self.assertFalse(db.parent.exists())

    def test_configured_utf8_chunks_refuse_without_dispatch_and_preserve_replay(self):
        async def exercise():
            app = transport.create_app(self.service, max_body_bytes=512)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    initialized = await client.post(
                        "/mcp", headers=self.headers, json=self.document()
                    )
                    self.assertIn("serverInfo", initialized.json()["result"])
                    listed = await client.post(
                        "/mcp",
                        headers=self.headers,
                        json=self.document("tools/list", {}),
                    )
                    self.assertIn(
                        "memory_remember",
                        {t["name"] for t in listed.json()["result"]["tools"]},
                    )
                    doc = self.document(
                        "tools/call",
                        {
                            "name": "memory_remember",
                            "arguments": {
                                "content": "Synthetic café preference",
                                "source": "synthetic",
                                "request_id": "mcp-body-key",
                            },
                        },
                    )
                    encoded = json.dumps(doc, ensure_ascii=False).encode()
                    exact = encoded + b" " * (512 - len(encoded))
                    reads = []

                    async def overflowing():
                        for chunk in (
                            exact[:200],
                            exact[200:],
                            b" ",
                            b"UNREAD_SENTINEL",
                        ):
                            reads.append(len(chunk))
                            yield chunk

                    with patch.object(
                        self.service, "dispatch", wraps=self.service.dispatch
                    ) as dispatch:
                        rejected = await client.post(
                            "/mcp", headers=self.headers, content=overflowing()
                        )
                        self.assertEqual(rejected.status_code, 413, rejected.text)
                        self.assertNotIn("SENTINEL", rejected.text)
                        self.assertEqual(reads, [200, 312, 1])
                        dispatch.assert_not_called()
                    with self.service.store._connection() as db:
                        self.assertEqual(
                            db.execute("SELECT count(*) FROM memories").fetchone()[0], 0
                        )
                    accepted = await client.post(
                        "/mcp", headers=self.headers, content=exact
                    )
                    self.assertEqual(accepted.status_code, 200, accepted.text)
                    self.assertFalse(
                        accepted.json()["result"].get("isError", False), accepted.text
                    )
                    replay = await client.post("/mcp", headers=self.headers, json=doc)
                    first = json.loads(accepted.json()["result"]["content"][0]["text"])
                    second = json.loads(replay.json()["result"]["content"][0]["text"])
                    self.assertEqual(first, second)
                    with self.service.store._connection() as db:
                        self.assertEqual(
                            db.execute("SELECT count(*) FROM memories").fetchone()[0], 1
                        )
                    changed = json.loads(json.dumps(doc))
                    changed["params"]["arguments"]["content"] = (
                        "Changed synthetic preference"
                    )
                    conflict = await client.post(
                        "/mcp", headers=self.headers, json=changed
                    )
                    self.assertTrue(conflict.json()["result"]["isError"], conflict.text)

        asyncio.run(exercise())

    def test_authentication_and_scope_refusals_do_not_read_body(self):
        async def exercise():
            app = transport.create_app(self.service, max_body_bytes=1)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    for headers, expected in (
                        ({}, 401),
                        ({**self.headers, "Authorization": "Bearer wrong"}, 401),
                        ({**self.headers, "X-Palimpsest-Workspace": "forged"}, 403),
                    ):
                        reads = []

                        async def forbidden_body(reads=reads):
                            reads.append(True)
                            yield b"PRIVATE_SENTINEL"

                        response = await client.post(
                            "/mcp", headers=headers, content=forbidden_body()
                        )
                        self.assertEqual(response.status_code, expected, response.text)
                        self.assertEqual(reads, [])
                        self.assertNotIn("SENTINEL", response.text)

        asyncio.run(exercise())

    def test_invalid_constructor_bounds_refuse_before_app_creation(self):
        for value in (0, -1, 16777217, True, None, 1.5, "1", 10**1000):
            with self.subTest(value=repr(value)[:30]):
                with patch.object(mcp.mcp, "streamable_http_app") as factory:
                    with self.assertRaisesRegex(
                        ValueError, "max_body_bytes must be an integer"
                    ):
                        transport.create_app(self.service, max_body_bytes=value)
                    factory.assert_not_called()


class McpBodyLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_and_cancelled_body_never_enter_parser_and_return_shared_slot(
        self,
    ):
        from adapters.mcp_http_admission import (
            McpBodyAdmissionMiddleware,
            McpHttpAdmissionMiddleware,
        )

        parsed = []
        sent = []

        async def parser(scope, receive, send):
            parsed.append(await receive())
            await send({"type": "http.response.start", "status": 200})

        async def send(message):
            sent.append(message)

        app = McpHttpAdmissionMiddleware(
            McpBodyAdmissionMiddleware(parser, max_body_bytes=4), max_requests=1
        )

        async def disconnect():
            return {"type": "http.disconnect"}

        await app({"type": "http", "method": "POST"}, disconnect, send)
        self.assertEqual(parsed, [])
        self.assertEqual(sent, [])
        entered = asyncio.Event()
        release = asyncio.Event()

        async def held():
            entered.set()
            await release.wait()
            return {"type": "http.request", "body": b"a"}

        task = asyncio.create_task(app({"type": "http", "method": "POST"}, held, send))
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(parsed, [])

        async def valid():
            return {"type": "http.request", "body": b"1234"}

        await app({"type": "http", "method": "POST"}, valid, send)
        self.assertEqual(
            parsed, [{"type": "http.request", "body": b"1234", "more_body": False}]
        )
        self.assertEqual(sent, [{"type": "http.response.start", "status": 200}])

    async def test_nonpost_lifespan_and_post_replay_preserve_original_receive_after_body(
        self,
    ):
        from adapters.mcp_http_admission import McpBodyAdmissionMiddleware

        observed = []

        async def original():
            return {"type": "http.disconnect"}

        async def passthrough(scope, receive, send):
            observed.append(receive is original)

        middleware = McpBodyAdmissionMiddleware(passthrough, max_body_bytes=4)
        for scope in (
            {"type": "lifespan"},
            {"type": "http", "method": "GET"},
            {"type": "http", "method": "DELETE"},
        ):
            await middleware(scope, original, None)
        self.assertEqual(observed, [True, True, True])
        messages = iter(
            [
                {"type": "http.request", "body": b"ab", "more_body": True},
                {"type": "http.request", "body": b"cd"},
                {"type": "http.disconnect"},
            ]
        )

        async def receive():
            return next(messages)

        async def parser(scope, receive, send):
            self.assertEqual(
                await receive(),
                {"type": "http.request", "body": b"abcd", "more_body": False},
            )
            self.assertEqual(await receive(), {"type": "http.disconnect"})

        await McpBodyAdmissionMiddleware(parser, max_body_bytes=4)(
            {"type": "http", "method": "POST"}, receive, None
        )


class McpBodySocketTests(unittest.TestCase):
    from tests import test_mcp_http_admission as _fixtures

    setUp = _fixtures.McpHttpSocketTests.setUp
    document = McpBodyAdmissionTests.document

    def test_real_cli_body_limit_and_authenticated_recovery(self):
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
                    "--max-body-bytes",
                    "512",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                url = f"http://127.0.0.1:{port}/mcp"
                with httpx.Client(timeout=3, trust_env=False) as client:
                    deadline = time.monotonic() + 10
                    while True:
                        self.assertIsNone(child.poll())
                        try:
                            ready = client.post(
                                url, headers=self.headers, json=self.document()
                            )
                        except httpx.ConnectError:
                            self.assertLess(time.monotonic(), deadline)
                            time.sleep(0.02)
                            continue
                        self.assertEqual(ready.status_code, 200, ready.text)
                        break
                    encoded = json.dumps(self.document()).encode()
                    boundary = encoded + b" " * (512 - len(encoded))
                    self.assertEqual(
                        client.post(
                            url, headers=self.headers, content=boundary
                        ).status_code,
                        200,
                    )
                    rejected = client.post(
                        url, headers=self.headers, content=boundary + b" "
                    )
                    self.assertEqual(rejected.status_code, 413, rejected.text)
                    self.assertEqual(rejected.json()["error"]["code"], "body_too_large")
                    self.assertEqual(
                        client.post(
                            url, headers=self.headers, json=self.document()
                        ).status_code,
                        200,
                    )
                    self.assertEqual(
                        client.post(url, content=boundary + b" ").status_code, 401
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
                self.assertNotIn("Traceback (most recent call last)", diagnostics)
                self.assertNotIn("Exception in ASGI application", diagnostics)
