"""Public HTTP lifecycle drain is explicit and validated before startup writes."""

import asyncio
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from adapters import palimpsest_mcp as adapter
from adapters import palimpsest_mcp_http as transport
from tests import test_mcp_body_admission as fixtures
from tests import test_mcp_http_admission as socket_fixtures


class McpHttpDrainCliTests(unittest.TestCase):
    def test_cli_exposes_opt_in_drain_and_refuses_invalid_deadline_before_db(self):
        help_result = subprocess.run(
            [sys.executable, "-m", "adapters.palimpsest_mcp_http", "--help"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--drain-on-exit", help_result.stdout)
        self.assertIn("--drain-timeout-ms", help_result.stdout)
        self.assertIn("--shutdown-timeout-ms", help_result.stdout)
        with tempfile.TemporaryDirectory() as directory:
            for option, value, message in (
                ("--drain-timeout-ms", "-1", "invalid MCP drain deadline"),
                ("--drain-timeout-ms", "30001", "invalid MCP drain deadline"),
                ("--shutdown-timeout-ms", "-1", "invalid MCP total shutdown deadline"),
                ("--shutdown-timeout-ms", "61001", "invalid MCP total shutdown deadline"),
            ):
                db = Path(directory) / "absent" / "memory.sqlite3"
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "adapters.palimpsest_mcp_http",
                        "--db",
                        str(db),
                        option,
                        value,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    env={**os.environ, "PYTHONPATH": "."},
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertFalse(db.parent.exists())


class McpHttpDrainSignalProcessTests(unittest.TestCase):
    """Exercise the authenticated HTTP process through a real SIGTERM."""

    setUp = socket_fixtures.McpHttpSocketTests.setUp
    document = socket_fixtures.McpHttpSocketTests.document

    def test_sigterm_drains_slow_authenticated_read(self):
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        with tempfile.TemporaryDirectory() as directory:
            entered = Path(directory) / "read-entered"
            release = Path(directory) / "release-read"
            runner = Path(directory) / "serve-mcp.py"
            worktree = Path(__file__).resolve().parents[1]
            runner.write_text("import sys,threading,time\nfrom pathlib import Path\nfrom palimpsest.service import Service\nfrom palimpsest.store import Store\nfrom adapters.palimpsest_mcp_http import create_app,create_uvicorn_server\ndb,namespace,workspace,port,entered,release=sys.argv[1:]\nservice=Service(Store(db,namespace=namespace,workspace=workspace),require_principal=True)\noriginal=service.dispatch\ndef dispatch(operation,args,**kwargs):\n if operation=='health':\n  Path(entered).touch()\n  deadline=time.monotonic()+8\n  while not Path(release).exists() and time.monotonic()<deadline: time.sleep(0.01)\n return original(operation,args,**kwargs)\nservice.dispatch=dispatch\nfrom adapters.mcp_http_admission import ShutdownAdmissionFlag\nevent=ShutdownAdmissionFlag()\napp=create_app(service,drain_on_exit=True,drain_timeout_ms=2500,shutdown_event=event)\ncreate_uvicorn_server(app,host='127.0.0.1',port=int(port),shutdown_event=event,drain_timeout_ms=2500).run()\n", encoding="utf-8")
            child = subprocess.Popen(
                [sys.executable, str(runner), self.service.store._path,
                 self.service.store.namespace, self.service.store.workspace,
                 str(port), str(entered), str(release)],
                cwd=worktree, env={**os.environ, "PYTHONPATH": str(worktree)},
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            request = None

            def stop_child():
                release.parent.mkdir(parents=True, exist_ok=True)
                release.touch()
                if request is not None and request.is_alive():
                    request.join(timeout=6)
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=3)
                if child.stderr is not None:
                    child.stderr.close()

            self.addCleanup(stop_child)
            url = f"http://127.0.0.1:{port}/mcp"
            payload = self.document("tools/call", {"name": "memory_health", "arguments": {}})
            holder = []
            deadline = time.monotonic() + 10
            with httpx.Client(timeout=5, trust_env=False) as client:
                while True:
                    code = child.poll()
                    self.assertIsNone(
                        code,
                        "MCP process exited before serving: "
                        + (child.stderr.read() if code is not None else ""),
                    )
                    try:
                        ready = client.post(url, headers=self.headers, json=self.document())
                        self.assertEqual(ready.status_code, 200, ready.text)
                        break
                    except httpx.ConnectError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.02)

                def call_read():
                    try:
                        holder.append(httpx.post(url, headers=self.headers, json=payload,
                                                 timeout=6, trust_env=False))
                    except Exception as exc:
                        holder.append(exc)

                request = threading.Thread(target=call_read, name="held-mcp-read")
                request.start()
                entered_deadline = time.monotonic() + 5
                while not entered.exists() and time.monotonic() < entered_deadline:
                    self.assertIsNone(child.poll(), "MCP process exited during read")
                    time.sleep(0.01)
                self.assertTrue(entered.exists(), "health read never entered the service")
                child.send_signal(signal.SIGTERM)
                listener_closed = False
                close_deadline = time.monotonic() + 1
                while not listener_closed and time.monotonic() < close_deadline:
                    self.assertIsNone(child.poll(), "server exited before draining the read")
                    try:
                        probe = socket.create_connection(("127.0.0.1", port), timeout=0.05)
                    except OSError:
                        listener_closed = True
                    else:
                        probe.close()
                        time.sleep(0.01)
                self.assertTrue(listener_closed, "listener stayed open after SIGTERM")
                self.assertIsNone(child.poll(), "server skipped the bounded read drain")
                release.touch()
                request.join(5)
                self.assertFalse(request.is_alive(), "held HTTP request did not finish")
                self.assertEqual(len(holder), 1)
                self.assertIsInstance(holder[0], httpx.Response, holder[0])
                self.assertEqual(holder[0].status_code, 200, holder[0].text)
            child.wait(timeout=6)
            self.assertIn(child.returncode, (0, -signal.SIGTERM),
                          child.stderr.read() if child.stderr else "")

    def test_sigterm_deadline_keeps_committed_mutation_outcome_unknown(self):
        self.service.security.provision(
            "writer", "synthetic", self.service.store.workspace,
            "read-write", token="synthetic-writer",
        )
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        with tempfile.TemporaryDirectory() as directory:
            entered = Path(directory) / "write-entered"
            release = Path(directory) / "release-write"
            runner = Path(directory) / "serve-mcp-write.py"
            runner.write_text("import sys,threading,time\nfrom pathlib import Path\nfrom palimpsest.service import Service\nfrom palimpsest.store import Store\nfrom adapters.palimpsest_mcp_http import create_app\ntry:\n from adapters.palimpsest_mcp_http import create_uvicorn_server\nexcept ImportError:\n create_uvicorn_server=None\ndb,namespace,workspace,port,entered,release,timeout=sys.argv[1:]\nservice=Service(Store(db,namespace=namespace,workspace=workspace),require_principal=True)\noriginal=service.dispatch\ndef dispatch(operation,args,**kwargs):\n if operation=='remember':\n  with open(entered,'a',encoding='utf-8') as marker: marker.write('once\\n')\n  deadline=time.monotonic()+8\n  while not Path(release).exists() and time.monotonic()<deadline: time.sleep(0.01)\n return original(operation,args,**kwargs)\nservice.dispatch=dispatch\nif create_uvicorn_server:\n from adapters.mcp_http_admission import ShutdownAdmissionFlag\n event=ShutdownAdmissionFlag()\nelse: event=None\noptions={'drain_on_exit':True,'drain_timeout_ms':int(timeout)}\nif event is not None: options['shutdown_event']=event\napp=create_app(service,**options)\nif create_uvicorn_server:\n create_uvicorn_server(app,host='127.0.0.1',port=int(port),shutdown_event=event,drain_timeout_ms=int(timeout)).run()\nelse:\n import uvicorn\n uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=int(port),timeout_graceful_shutdown=None)).run()\n", encoding="utf-8")
            worktree = Path(__file__).resolve().parents[1]
            child = subprocess.Popen(
                [sys.executable, str(runner), self.service.store._path,
                 self.service.store.namespace, self.service.store.workspace,
                 str(port), str(entered), str(release), "150"],
                cwd=worktree, env={**os.environ, "PYTHONPATH": str(worktree)},
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            request = None

            def stop_child():
                release.parent.mkdir(parents=True, exist_ok=True)
                release.touch()
                if request is not None and request.is_alive():
                    request.join(timeout=6)
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=3)
                if child.stderr is not None:
                    child.stderr.close()
            self.addCleanup(stop_child)
            url = f"http://127.0.0.1:{port}/mcp"
            write_headers = {**self.headers, "Authorization": "Bearer synthetic-writer"}
            arguments = {"content": "Signal deadline fixture", "source": "fixture",
                         "request_id": "signal-deadline-once"}
            payload = self.document("tools/call", {
                "name": "memory_remember", "arguments": arguments,
            })
            holder = []
            deadline = time.monotonic() + 10
            with httpx.Client(timeout=5, trust_env=False) as client:
                while True:
                    self.assertIsNone(child.poll(), "MCP process exited before serving")
                    try:
                        ready = client.post(url, headers=self.headers, json=self.document())
                        self.assertEqual(ready.status_code, 200, ready.text)
                        break
                    except httpx.ConnectError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.02)

                def call_write():
                    try:
                        holder.append(httpx.post(url, headers=write_headers, json=payload,
                                                 timeout=5, trust_env=False))
                    except Exception as exc:
                        holder.append(exc)

                request = threading.Thread(target=call_write, name="held-mcp-write")
                request.start()
                entered_deadline = time.monotonic() + 5
                while not entered.exists() and time.monotonic() < entered_deadline:
                    self.assertIsNone(child.poll(), "MCP process exited during write")
                    time.sleep(0.01)
                self.assertTrue(
                    entered.exists(),
                    "mutation never entered the service: "
                    + (holder[0].text if holder and isinstance(holder[0], httpx.Response) else str(holder)),
                )
                child.send_signal(signal.SIGTERM)
                request.join(timeout=1)
                self.assertFalse(
                    request.is_alive(),
                    "HTTP request did not reach the configured grace deadline",
                )
                self.assertEqual(len(holder), 1)
                self.assertFalse(
                    isinstance(holder[0], httpx.Response) and holder[0].status_code == 200,
                    "deadline unexpectedly acknowledged the mutation",
                )
                self.assertIsNone(child.poll(), "server did not retain its active worker")
                release.touch()
            child.wait(timeout=6)
            stderr = child.stderr.read() if child.stderr else ""
            self.assertIn("timeout graceful shutdown exceeded", stderr)
            self.assertEqual(entered.read_text(encoding="utf-8").splitlines(), ["once"])
            with self.service.store.read_connection() as db:
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM requests WHERE request_id=?",
                        ("signal-deadline-once",),
                    ).fetchone()[0],
                    1,
                )


class McpHttpDrainProtocolTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.McpBodyAdmissionTests.setUp

    async def test_signal_handler_defers_queue_work_until_event_loop(self):
        from adapters.mcp_http_admission import ShutdownAdmissionFlag

        flag = ShutdownAdmissionFlag()
        app = transport.create_app(self.service, drain_on_exit=True, shutdown_event=flag)
        server = transport.create_uvicorn_server(
            app, host="127.0.0.1", port=0, shutdown_event=flag
        )
        server._serve_loop = asyncio.get_running_loop()
        queue_lock = adapter.mcp._execution_read_queue._lock
        drain_ran = threading.Event()

        def drain_after_lock():
            acquired = queue_lock.acquire(timeout=1)
            self.assertTrue(acquired)
            queue_lock.release()
            drain_ran.set()

        with patch.object(adapter.mcp, "begin_execution_drain", side_effect=drain_after_lock):
            queue_lock.acquire()
            signal_thread = threading.Thread(
                target=server.handle_exit, args=(signal.SIGTERM, None)
            )
            signal_thread.start()
            signal_thread.join(timeout=0.2)
            try:
                self.assertFalse(signal_thread.is_alive(), "signal handler waited on queue lock")
                self.assertTrue(flag.is_set())
            finally:
                queue_lock.release()
            await asyncio.sleep(0)
            signal_thread.join(timeout=1)
            self.assertFalse(signal_thread.is_alive())
            self.assertTrue(drain_ran.is_set())

    async def test_shutdown_fence_rejects_new_http_admissions(self):
        shutdown_event = threading.Event()
        app = transport.create_app(self.service, shutdown_event=shutdown_event)
        shutdown_event.set()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000"
            ) as client:
                response = await client.post(
                    "/mcp", headers=self.headers, json=fixtures.McpBodyAdmissionTests.document(self)
                )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "shutting_down")

    async def test_opted_in_authenticated_app_waits_then_terminally_refuses(self):
        server = adapter.StrictFastMCP("http-drain-config-fixture")
        server.add_tool(adapter.memory_remember)
        entered, release = threading.Event(), threading.Event()
        started, exiting, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_dispatch = self.service.dispatch
        original_drain = server.begin_execution_drain
        original_call = server._tool_manager.call_tool
        original_wait = server.drain_execution
        response_ready, response_release = asyncio.Event(), asyncio.Event()
        writes = []

        def dispatch(operation, args, **kwargs):
            if operation == "remember":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic worker deadline")
                writes.append(args["request_id"])
            return original_dispatch(operation, args, **kwargs)

        async def held_result(name, arguments, **kwargs):
            result = await original_call(name, arguments, **kwargs)
            if name == "memory_remember":
                response_ready.set()
                await response_release.wait()
            return result

        async def wait_for_worker_result(**kwargs):
            idle = await original_wait(**kwargs)
            # Ensure the protocol continuation reaches the controlled boundary
            # before the old implementation can cancel the session task group.
            await asyncio.wait_for(response_ready.wait(), 2)
            return idle

        def drain():
            original_drain()
            draining.set()

        with (
            patch.object(adapter, "mcp", server),
            patch.object(self.service, "dispatch", side_effect=dispatch),
            patch.object(server, "begin_execution_drain", side_effect=drain),
            patch.object(server._tool_manager, "call_tool", side_effect=held_result),
            patch.object(server, "drain_execution", side_effect=wait_for_worker_result),
        ):
            app = transport.create_app(
                self.service, drain_on_exit=True, drain_timeout_ms=2000
            )

            async def host():
                async with app.router.lifespan_context(app):
                    started.set()
                    await exiting.wait()

            host_task = asyncio.create_task(host())
            await asyncio.wait_for(started.wait(), 2)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000"
            ) as client:

                def document(method="initialize", params=None):
                    return fixtures.McpBodyAdmissionTests.document(self, method, params)

                ready = await client.post("/mcp", headers=self.headers, json=document())
                self.assertIn("serverInfo", ready.json()["result"])
                listed = await client.post(
                    "/mcp", headers=self.headers, json=document("tools/list", {})
                )
                self.assertIn(
                    "memory_remember",
                    {x["name"] for x in listed.json()["result"]["tools"]},
                )
                payload = document(
                    "tools/call",
                    {
                        "name": "memory_remember",
                        "arguments": {
                            "content": "Synthetic HTTP drain choice",
                            "source": "fixture",
                            "request_id": "http-drain-once",
                        },
                    },
                )
                active = asyncio.create_task(
                    client.post("/mcp", headers=self.headers, json=payload)
                )
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    exiting.set()
                    await asyncio.wait_for(draining.wait(), 2)
                    self.assertFalse(host_task.done())
                    self.assertFalse(server._execution_write_queue.idle())
                    release.set()
                    await asyncio.wait_for(response_ready.wait(), 2)
                    self.assertTrue(server._execution_write_queue.idle())
                    done, _ = await asyncio.wait({host_task}, timeout=0.05)
                    self.assertFalse(
                        done, "lifespan exited after worker completion before response"
                    )
                    response_release.set()
                    response = await asyncio.wait_for(active, 2)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertFalse(
                        response.json()["result"].get("isError", False), response.text
                    )
                    await asyncio.wait_for(host_task, 2)
                    self.assertEqual(writes, ["http-drain-once"])
                    self.assertTrue(await server.drain_execution(timeout_ms=0))
                    with self.assertRaisesRegex(Exception, "execution not admitted"):
                        await server.call_tool(
                            "memory_remember", payload["params"]["arguments"]
                        )
                    self.assertEqual(writes, ["http-drain-once"])
                    with self.service.store.read_connection() as db:
                        self.assertEqual(
                            db.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1
                        )
                finally:
                    response_release.set()
                    release.set()
                    exiting.set()
                    await asyncio.gather(active, host_task, return_exceptions=True)

    async def test_response_deadline_warns_after_single_commit_without_retry(self):
        server = adapter.StrictFastMCP("http-response-deadline-fixture")
        server.add_tool(adapter.memory_remember)
        ready, release, started, exiting = (asyncio.Event() for _ in range(4))
        original_call = server._tool_manager.call_tool
        dispatch = self.service.dispatch
        writes = []

        def observed_dispatch(operation, args, **kwargs):
            if operation == "remember":
                writes.append(args["request_id"])
            return dispatch(operation, args, **kwargs)

        async def held_result(name, arguments, **kwargs):
            result = await original_call(name, arguments, **kwargs)
            ready.set()
            await release.wait()
            return result

        with (
            patch.object(adapter, "mcp", server),
            patch.object(server._tool_manager, "call_tool", side_effect=held_result),
            patch.object(self.service, "dispatch", side_effect=observed_dispatch),
        ):
            app = transport.create_app(
                self.service, drain_on_exit=True, drain_timeout_ms=40
            )

            async def host():
                async with app.router.lifespan_context(app):
                    started.set()
                    await exiting.wait()

            host_task = asyncio.create_task(host())
            await asyncio.wait_for(started.wait(), 2)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000"
            ) as client:
                payload = fixtures.McpBodyAdmissionTests.document(
                    self,
                    "tools/call",
                    {
                        "name": "memory_remember",
                        "arguments": {
                            "content": "Synthetic response deadline choice",
                            "source": "fixture",
                            "request_id": "response-deadline-once",
                        },
                    },
                )
                active = asyncio.create_task(
                    client.post("/mcp", headers=self.headers, json=payload)
                )
                try:
                    await asyncio.wait_for(ready.wait(), 2)
                    self.assertTrue(server._execution_write_queue.idle())
                    with self.assertLogs(adapter.__name__, level="WARNING") as logs:
                        exiting.set()
                        await asyncio.wait_for(host_task, 1)
                    self.assertEqual(
                        [r.getMessage() for r in logs.records],
                        ["MCP drain deadline reached; active outcomes remain unknown"],
                    )
                    # Teardown may lose a response even though the mutation committed.
                    # Read the authoritative DB; never retry the mutation.
                    self.assertEqual((await asyncio.wait_for(active, 2)).status_code, 500)
                    self.assertEqual(writes, ["response-deadline-once"])
                    with self.service.store.read_connection() as db:
                        self.assertEqual(
                            db.execute("SELECT COUNT(*) FROM memories").fetchone()[0], 1
                        )
                    with self.assertRaisesRegex(Exception, "execution not admitted"):
                        await server.call_tool(
                            "memory_remember", payload["params"]["arguments"]
                        )
                    self.assertEqual(writes, ["response-deadline-once"])
                finally:
                    release.set()
                    exiting.set()
                    await asyncio.gather(active, host_task, return_exceptions=True)

    async def test_failed_and_cancelled_http_requests_release_response_occupancy(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                server = adapter.StrictFastMCP("http-response-cleanup-fixture")
                entered, release = asyncio.Event(), asyncio.Event()

                async def endpoint(request, entered=entered, release=release):
                    entered.set()
                    await release.wait()
                    raise RuntimeError("synthetic response failure")

                with patch.object(adapter, "mcp", server):
                    app = transport.create_app(
                        self.service, drain_on_exit=True, drain_timeout_ms=0
                    )
                    app.add_route("/synthetic-fault", endpoint)
                    with patch.object(
                        logging.getLogger(adapter.__name__), "warning"
                    ) as warning:
                        async with app.router.lifespan_context(app):
                            async with httpx.AsyncClient(
                                transport=httpx.ASGITransport(app=app),
                                base_url="http://localhost:8000",
                            ) as client:
                                request = asyncio.create_task(
                                    client.get("/synthetic-fault", headers=self.headers)
                                )
                                await asyncio.wait_for(entered.wait(), 2)
                                try:
                                    if cancel:
                                        request.cancel()
                                        with self.assertRaises(asyncio.CancelledError):
                                            await request
                                    else:
                                        release.set()
                                        with self.assertRaisesRegex(
                                            RuntimeError, "synthetic response failure"
                                        ):
                                            await request
                                finally:
                                    release.set()
                                    await asyncio.gather(request, return_exceptions=True)
                        warning.assert_not_called()

    async def test_default_app_preserves_registry_reuse(self):
        server = adapter.StrictFastMCP("default-http-reuse")
        with patch.object(adapter, "mcp", server):
            app = transport.create_app(self.service)
            async with app.router.lifespan_context(app):
                pass
        self.assertFalse(server._execution_read_queue._closed)
        self.assertFalse(server._execution_write_queue._closed)

    async def test_invalid_options_refuse_before_factory_or_service_rebinding(self):
        for values in (
            {"drain_on_exit": 1},
            {"drain_on_exit": "true"},
            {"drain_timeout_ms": True},
            {"drain_timeout_ms": -1},
            {"drain_timeout_ms": 30001},
            {"drain_timeout_ms": None},
        ):
            with (
                self.subTest(values=values),
                patch.object(adapter.mcp, "streamable_http_app") as factory,
            ):
                previous = adapter._service
                with self.assertRaisesRegex(ValueError, "invalid MCP drain"):
                    transport.create_app(self.service, **values)
                factory.assert_not_called()
                self.assertIs(adapter._service, previous)


class McpHttpDrainSocketTests(unittest.TestCase):
    from tests import test_mcp_http_admission as socket_fixtures

    setUp = socket_fixtures.McpHttpSocketTests.setUp
    document = fixtures.McpBodyAdmissionTests.document

    def test_real_cli_startup_protocol_and_idle_sigterm_with_opt_in(self):
        popen = subprocess.Popen
        children = []

        def configured(command, *args, **kwargs):
            child = popen(
                [*command, "--drain-on-exit", "--drain-timeout-ms", "2000"],
                *args,
                **kwargs,
            )
            children.append(child)
            return child

        with patch.object(fixtures.subprocess, "Popen", side_effect=configured):
            fixtures.McpBodySocketTests.test_real_cli_body_limit_and_authenticated_recovery(
                self
            )

        self.assertEqual(len(children), 1)
        self.assertIn(
            children[0].returncode, (0, -15), "idle server required forced kill"
        )
