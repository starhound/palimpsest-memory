"""Total MCP body read budget, actual authenticated ASGI and CLI/socket paths."""

import asyncio
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from adapters import palimpsest_mcp_http as transport
from tests import test_mcp_body_admission as fixtures


class McpBodyDeadlineTests(unittest.TestCase):
    setUp = fixtures.McpBodyAdmissionTests.setUp
    document = fixtures.McpBodyAdmissionTests.document

    def test_default_total_body_deadline_refuses_before_protocol_dispatch(self):
        async def exercise():
            app = transport.create_app(self.service, max_requests=1)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    cancelled = asyncio.Event()

                    async def slow():
                        yield b"PRIVATE_SENTINEL"
                        try:
                            await asyncio.sleep(10.1)
                        finally:
                            cancelled.set()
                        yield b"{}"

                    with patch.object(
                        self.service, "dispatch", wraps=self.service.dispatch
                    ) as dispatch:
                        response = await client.post(
                            "/mcp", headers=self.headers, content=slow()
                        )
                        self.assertEqual(response.status_code, 408, response.text)
                        self.assertEqual(
                            response.json(),
                            {
                                "error": {
                                    "code": "body_timeout",
                                    "message": "request body deadline exceeded",
                                }
                            },
                        )
                        self.assertTrue(cancelled.is_set())
                        self.assertNotIn("SENTINEL", response.text)
                        dispatch.assert_not_called()
                    recovered = await client.post(
                        "/mcp", headers=self.headers, json=self.document()
                    )
                    self.assertEqual(recovered.status_code, 200, recovered.text)
                    self.assertIn("serverInfo", recovered.json()["result"])

        asyncio.run(exercise())

    def test_cli_exposes_timeout_and_invalid_values_before_sqlite_creation(self):
        result = subprocess.run(
            [sys.executable, "-m", "adapters.palimpsest_mcp_http", "--help"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--body-timeout", result.stdout)
        with tempfile.TemporaryDirectory() as directory:
            for value in ("0", "-1", "0.049", "300.1", "nan", "inf", "-inf"):
                db = Path(directory) / "absent" / "memory.sqlite3"
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "adapters.palimpsest_mcp_http",
                        "--db",
                        str(db),
                        "--body-timeout=" + value,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    env={**os.environ, "PYTHONPATH": "."},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("body_timeout must be finite seconds", result.stderr)
                self.assertFalse(db.parent.exists())
        from adapters import palimpsest_mcp as mcp

        for value in (
            0,
            -1,
            0.049,
            300.1,
            float("nan"),
            float("inf"),
            True,
            None,
            "1",
            10**1000,
        ):
            with self.subTest(value=repr(value)[:30]):
                with patch.object(mcp.mcp, "streamable_http_app") as factory:
                    with self.assertRaisesRegex(
                        ValueError, "body_timeout must be finite seconds"
                    ):
                        transport.create_app(self.service, body_timeout=value)
                    factory.assert_not_called()

    def test_trickle_uses_one_deadline_not_a_fresh_budget_per_chunk(self):
        async def exercise():
            app = transport.create_app(self.service, max_requests=1, body_timeout=0.2)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    doc = self.document(
                        "tools/call",
                        {
                            "name": "memory_remember",
                            "arguments": {
                                "content": "Synthetic timed body",
                                "source": "synthetic",
                                "request_id": "deadline-key",
                            },
                        },
                    )
                    encoded = json.dumps(doc).encode()
                    reads = []
                    cancelled = asyncio.Event()

                    async def trickle():
                        try:
                            for chunk in (
                                encoded[:30],
                                encoded[30:60],
                                encoded[60:90],
                                encoded[90:],
                            ):
                                await asyncio.sleep(0.08)
                                reads.append(len(chunk))
                                yield chunk
                        finally:
                            cancelled.set()

                    with patch.object(
                        self.service, "dispatch", wraps=self.service.dispatch
                    ) as dispatch:
                        start = time.monotonic()
                        response = await client.post(
                            "/mcp", headers=self.headers, content=trickle()
                        )
                        elapsed = time.monotonic() - start
                        self.assertEqual(response.status_code, 408, response.text)
                        self.assertEqual(
                            response.json()["error"]["code"], "body_timeout"
                        )
                        self.assertLess(len(reads), 4)
                        self.assertTrue(cancelled.is_set())
                        self.assertLess(elapsed, 1.5)
                        dispatch.assert_not_called()
                    with self.service.store._connection() as db:
                        self.assertEqual(
                            db.execute("SELECT count(*) FROM memories").fetchone()[0], 0
                        )
                    for payload in (
                        self.document(),
                        self.document("tools/list", {}),
                        doc,
                        doc,
                    ):
                        response = await client.post(
                            "/mcp", headers=self.headers, json=payload
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertFalse(
                            response.json()["result"].get("isError", False),
                            response.text,
                        )
                    with self.service.store._connection() as db:
                        self.assertEqual(
                            db.execute("SELECT count(*) FROM memories").fetchone()[0], 1
                        )

        asyncio.run(exercise())

    def test_authentication_and_scope_still_precede_read_deadline(self):
        async def exercise():
            app = transport.create_app(self.service, body_timeout=0.05)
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

                        async def forbidden(reads=reads):
                            reads.append(True)
                            await asyncio.sleep(0.1)
                            yield b"PRIVATE_SENTINEL"

                        response = await client.post(
                            "/mcp", headers=headers, content=forbidden()
                        )
                        self.assertEqual(response.status_code, expected, response.text)
                        self.assertEqual(reads, [])
                        self.assertNotIn("SENTINEL", response.text)

        asyncio.run(exercise())


class McpBodyDeadlineLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_non_yielding_receive_is_refused_before_parser(self):
        from adapters.mcp_http_admission import McpBodyAdmissionMiddleware

        parsed, sent = [], []

        async def parser(scope, receive, send):
            parsed.append(True)

        async def receive():
            # Deliberately block this disposable loop: timeout callbacks cannot run.
            time.sleep(0.06)
            return {"type": "http.request", "body": b"{}"}

        async def send(message):
            sent.append(message)

        await McpBodyAdmissionMiddleware(parser, body_timeout=0.05)(
            {"type": "http", "method": "POST"}, receive, send
        )
        self.assertEqual(parsed, [])
        self.assertEqual(sent[0]["status"], 408)

    async def test_parser_and_followup_receive_are_outside_body_budget(self):
        from adapters.mcp_http_admission import McpBodyAdmissionMiddleware

        seen = []

        async def receive():
            return {"type": "http.disconnect"}

        async def first():
            return {"type": "http.request", "body": b"{}"}

        messages = iter((first, receive))

        async def original():
            return await next(messages)()

        async def parser(scope, receive, send):
            seen.append(await receive())
            await asyncio.sleep(0.08)
            seen.append(await receive())

        await McpBodyAdmissionMiddleware(parser, body_timeout=0.05)(
            {"type": "http", "method": "POST"}, original, None
        )
        self.assertEqual(
            seen,
            [
                {"type": "http.request", "body": b"{}", "more_body": False},
                {"type": "http.disconnect"},
            ],
        )


class McpBodyDeadlineSocketTests(unittest.TestCase):
    from tests import test_mcp_http_admission as _fixtures

    setUp = _fixtures.McpHttpSocketTests.setUp
    document = fixtures.McpBodyAdmissionTests.document

    def test_real_cli_idle_body_timeout_and_slot_recovery(self):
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
                    self.service.store.workspace,
                    "--port",
                    str(port),
                    "--max-requests",
                    "1",
                    "--body-timeout",
                    "0.2",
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
                            response = client.post(
                                url, headers=self.headers, json=self.document()
                            )
                        except httpx.ConnectError:
                            self.assertLess(time.monotonic(), deadline)
                            time.sleep(0.02)
                            continue
                        self.assertEqual(response.status_code, 200, response.text)
                        break
                    with socket.create_connection(
                        ("127.0.0.1", port), timeout=3
                    ) as held:
                        head = "POST /mcp HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer synthetic-reader\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n{"
                        start = time.monotonic()
                        held.sendall(head.encode("ascii"))
                        with http.client.HTTPResponse(held) as response:
                            response.begin()
                            body = response.read()
                            elapsed = time.monotonic() - start
                            self.assertEqual(response.status, 408, body)
                            self.assertEqual(
                                json.loads(body),
                                {
                                    "error": {
                                        "code": "body_timeout",
                                        "message": "request body deadline exceeded",
                                    }
                                },
                            )
                            self.assertLess(elapsed, 2)
                    recovered = client.post(
                        url, headers=self.headers, json=self.document("tools/list", {})
                    )
                    self.assertEqual(recovered.status_code, 200, recovered.text)
                    self.assertIn(
                        "memory_health",
                        {t["name"] for t in recovered.json()["result"]["tools"]},
                    )
                    self.assertEqual(
                        client.post(url, json=self.document()).status_code, 401
                    )
                    print(
                        json.dumps(
                            {
                                "probe": "synthetic-cli-mcp-idle-body",
                                "configured_seconds": 0.2,
                                "elapsed_seconds": elapsed,
                                "status": 408,
                                "recovered": recovered.status_code,
                            }
                        )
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
