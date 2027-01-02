"""The opted-in MCP CLI reaps hung server work at its total shutdown deadline."""

import http.client
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class McpHttpSupervisorTests(unittest.TestCase):
    def _wait_file(self, path, process, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.assertIsNone(process.poll(), "supervised MCP CLI exited early")
            if path.exists():
                return
            time.sleep(0.01)
        self.fail(f"timed out waiting for {path.name}")

    @staticmethod
    def _post(port, document, timeout=5):
        payload = json.dumps(document).encode()
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as peer:
            peer.sendall(
                b"POST /mcp HTTP/1.1\r\n"
                + f"Host: 127.0.0.1:{port}\r\n".encode()
                + b"Authorization: Bearer synthetic-supervisor-token\r\n"
                + b"Accept: application/json, text/event-stream\r\n"
                + b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            with http.client.HTTPResponse(peer) as response:
                response.begin()
                body = response.read()
                return response.status, body

    def _start(self, mode, *, drain_timeout_ms=100, shutdown_timeout_ms=700):
        temporary = tempfile.TemporaryDirectory(prefix="mcp-http-supervisor-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        db = root / "memory.sqlite3"
        marker = root / "operation-entered"
        pidfile = root / "server-child.pid"
        hook_dir = root / "hook"
        hook_dir.mkdir()
        (hook_dir / "sitecustomize.py").write_text(
            "import os, subprocess, time\n"
            "from pathlib import Path\n"
            "real_popen = subprocess.Popen\n"
            "def traced_popen(*args, **kwargs):\n"
            "    child = real_popen(*args, **kwargs)\n"
            "    command = args[0] if args else kwargs.get('args')\n"
            "    if isinstance(command, (list, tuple)) and '--_supervised-server-child' in command:\n"
            "        Path(os.environ['SYNTHETIC_SERVER_PID']).write_text(str(child.pid))\n"
            "    return child\n"
            "subprocess.Popen = traced_popen\n"
            "from palimpsest.service import Service\n"
            "original_dispatch = Service.dispatch\n"
            "def blocked_dispatch(self, operation, args, principal=None):\n"
            "    expected = 'health' if os.environ['SYNTHETIC_MODE'] == 'read' else 'remember'\n"
            "    if operation != expected:\n"
            "        return original_dispatch(self, operation, args, principal=principal)\n"
            "    if operation == 'remember':\n"
            "        result = original_dispatch(self, operation, args, principal=principal)\n"
            "    with open(os.environ['SYNTHETIC_ENTERED'], 'a', encoding='utf-8') as marker:\n"
            "        marker.write(operation + '\\n')\n"
            "    release = os.environ.get('SYNTHETIC_RELEASE')\n"
            "    while release is None or not Path(release).exists():\n"
            "        time.sleep(0.05)\n"
            "    if operation == 'remember':\n"
            "        return result\n"
            "    return original_dispatch(self, operation, args, principal=principal)\n"
            "Service.dispatch = blocked_dispatch\n",
            encoding="utf-8",
        )
        from palimpsest.service import Service

        from palimpsest.store import Store

        service = Service(Store(db), require_principal=True)
        service.security.provision(
            "supervisor-writer", "synthetic", "global", "read-write",
            token="synthetic-supervisor-token",
        )
        hooks = {
            "PYTHONPATH": os.pathsep.join((str(hook_dir), str(ROOT))),
            "SYNTHETIC_MODE": mode,
            "SYNTHETIC_ENTERED": str(marker),
            "SYNTHETIC_RELEASE": str(root / "release-operation"),
            "SYNTHETIC_SERVER_PID": str(pidfile),
        }
        process, port = self._launch(db, drain_timeout_ms, shutdown_timeout_ms, hooks)
        return process, port, db, marker, pidfile

    def _launch(self, db, drain_timeout_ms, shutdown_timeout_ms, hooks=None):
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        env = {
            key: value for key, value in os.environ.items()
            if not any(part in key.upper() for part in ("TOKEN", "SECRET", "PASSWORD", "API_KEY"))
            and not key.startswith(("PALIMPSEST_", "OPENAI_", "ANTHROPIC_", "GITHUB_", "GLAB_"))
        }
        env.update(hooks or {"PYTHONPATH": str(ROOT)})
        env.update({
            "PALIMPSEST_MCP_EXECUTION_WORKERS": "2",
            "PALIMPSEST_MCP_EXECUTION_READS": "1",
            "PALIMPSEST_MCP_EXECUTION_WRITES": "1",
        })
        process = subprocess.Popen(
            [
                sys.executable, "-m", "adapters.palimpsest_mcp_http",
                "--db", str(db), "--host", "127.0.0.1", "--port", str(port),
                "--drain-on-exit", "--drain-timeout-ms", str(drain_timeout_ms),
                "--shutdown-timeout-ms", str(shutdown_timeout_ms),
            ],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(self._cleanup, process)
        # Startup/import scheduling is not the shutdown deadline under test.
        # Keep the real 700ms/4s shutdown gates below unchanged.
        deadline = time.monotonic() + 30
        initialize = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "shutdown-supervisor-test", "version": "1"},
            },
        }
        while time.monotonic() < deadline:
            self.assertIsNone(process.poll(), "supervisor exited before MCP readiness")
            try:
                status, _body = self._post(port, initialize, timeout=0.2)
                self.assertEqual(status, 200)
                break
            except (ConnectionRefusedError, ConnectionResetError, OSError):
                time.sleep(0.02)
        else:
            self.fail("supervised MCP readiness timed out")
        return process, port

    @staticmethod
    def _cleanup(process):
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
        try:
            process.communicate(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=4)

    @staticmethod
    def _assert_pid_reaped(test, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        else:
            test.fail(f"supervised server child {pid} remains after parent exit")
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return
        test.fail(f"supervised process group {pid} remains after parent exit")

    @classmethod
    def _wait_pid_reaped(cls, test, pid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        cls._assert_pid_reaped(test, pid)

    def _assert_supervisor_kills_hung_worker(self, mode):
        process, port, db, marker, pidfile = self._start(mode)
        if mode == "read":
            document = {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "memory_health", "arguments": {}},
            }
        else:
            document = {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "memory_remember", "arguments": {
                    "content": "Supervisor committed acknowledgement-loss fixture",
                    "source": "synthetic-shutdown",
                    "request_id": "supervisor-write-once",
                }},
            }
        request_result = {}

        def call():
            try:
                request_result["result"] = self._post(port, document, timeout=5)
            except Exception as exc:
                request_result["error"] = type(exc).__name__

        request = threading.Thread(target=call, name=f"supervised-{mode}-request")
        request.start()
        self._wait_file(marker, process)
        self._wait_file(pidfile, process)
        server_pid = int(pidfile.read_text(encoding="utf-8"))
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=4)
        elapsed = time.monotonic() - started
        self.assertNotIn(b"synthetic-supervisor-token", stdout + stderr)
        self.assertIn(b"total shutdown deadline forced", stderr)
        self.assertLess(elapsed, 3, (elapsed, stderr))
        self.assertEqual(process.returncode, 0, stderr.decode("utf-8", errors="replace"))
        self._assert_pid_reaped(self, server_pid)
        request.join(timeout=2)
        self.assertFalse(request.is_alive(), "HTTP request thread leaked after supervisor exit")
        self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), [
            "health" if mode == "read" else "remember",
        ])
        self.assertNotEqual(request_result.get("result", (None,))[0], 200)
        if mode == "write":
            with closing(sqlite3.connect(db)) as connection:
                self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM memories WHERE content=?",
                        ("Supervisor committed acknowledgement-loss fixture",),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM requests WHERE request_id=?",
                        ("supervisor-write-once",),
                    ).fetchone()[0],
                    1,
                )

            self._verify_replay_after_restart(db, document)

    def _verify_replay_after_restart(self, db, document):
        def snapshot():
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
                return (connection.execute("SELECT id, content FROM memories").fetchall(),
                        connection.execute("SELECT * FROM requests").fetchall())

        before = snapshot()
        self.assertEqual(tuple(map(len, before)), (1, 1))
        # Reopen the same database without the fault hook or reprovisioning the writer.
        process, port = self._launch(db, 1000, 4000)
        self.assertEqual(snapshot(), before)

        def call(payload):
            status, body = self._post(port, payload)
            self.assertEqual(status, 200)
            data = next((line[6:] for line in body.splitlines() if line.startswith(b"data: ")), body)
            reply = json.loads(data)
            self.assertEqual(reply["id"], payload["id"])
            return reply["result"]

        params = document["params"]
        changed = dict(params["arguments"], content="Conflicting shutdown fixture")
        conflict = call(dict(document, id=3, params=dict(params, arguments=changed)))
        self.assertIs(conflict["isError"], True)
        self.assertEqual(snapshot(), before)
        result = call(dict(document, id=4))
        self.assertFalse(result.get("isError"))
        record = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        self.assertEqual((record["id"], record["content"]), before[0][0])
        self.assertEqual(snapshot(), before)
        process.terminate()
        _, stderr = process.communicate(timeout=6)
        self.assertEqual(process.returncode, 0)
        self.assertNotIn(b"forced server process-group termination", stderr)
        self.assertEqual(snapshot(), before)

    def test_total_shutdown_deadline_reaps_a_permanently_hung_read(self):
        self._assert_supervisor_kills_hung_worker("read")

    def test_supervisor_grace_allows_slow_read_to_finish(self):
        process, port, _db, marker, pidfile = self._start(
            "read", drain_timeout_ms=1000, shutdown_timeout_ms=4000,
        )
        document = {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "memory_health", "arguments": {}},
        }
        result = {}

        def call():
            try:
                result["response"] = self._post(port, document, timeout=5)
            except Exception as exc:
                result["error"] = type(exc).__name__

        request = threading.Thread(target=call, name="supervised-drained-read")
        request.start()
        self._wait_file(marker, process)
        self._wait_file(pidfile, process)
        server_pid = int(pidfile.read_text(encoding="utf-8"))
        process.send_signal(signal.SIGTERM)
        time.sleep(0.15)
        (marker.parent / "release-operation").touch()
        request.join(timeout=4)
        self.assertFalse(request.is_alive(), "drained HTTP read thread leaked")
        self.assertEqual(result.get("response", (None,))[0], 200, result)
        self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["health"])
        stdout, stderr = process.communicate(timeout=4)
        self.assertNotIn(b"forced server process-group termination", stderr)
        self.assertNotIn(b"synthetic-supervisor-token", stdout + stderr)
        self.assertEqual(process.returncode, 0, stderr.decode("utf-8", errors="replace"))
        self._assert_pid_reaped(self, server_pid)

    def test_orphaned_server_child_terminates_with_supervisor(self):
        process, _port, _db, _marker, pidfile = self._start("read")
        self._wait_file(pidfile, process)
        server_pid = int(pidfile.read_text(encoding="utf-8"))
        process.kill()
        process.wait(timeout=2)
        self._wait_pid_reaped(self, server_pid)

    def test_total_shutdown_deadline_reaps_after_committed_unacknowledged_write(self):
        self._assert_supervisor_kills_hung_worker("write")


if __name__ == "__main__":
    unittest.main()
