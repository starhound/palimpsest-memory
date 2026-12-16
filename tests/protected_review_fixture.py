"""Disposable real SQLite MCP authority fixture for protected review tests.

Runs the actual ``adapters.palimpsest_mcp_http`` process against a temporary
SQLite database.  No production inputs, network namespaces or live identities.
The same-UID fixture demonstrates authority-level capability separation only;
it does not establish OS or human identity isolation.
"""
from contextlib import contextmanager
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def protected_fixture(workspace="alpha", *, protected=True,
                      namespace="fixture/local"):
    with tempfile.TemporaryDirectory() as root:
        db = Path(root) / "authority.sqlite3"
        service = Service(Store(db, namespace, workspace),
                          require_principal=True,
                          protected_review=protected)
        registry = service.security
        records = {
            "reader": registry.provision("reader", "synthetic", workspace, role="agent"),
            "writer": registry.provision("writer", "synthetic", workspace, role="read-write"),
            "admin": registry.provision("admin", "synthetic", workspace, role="admin"),
        }
        if protected:
            records.update({
                "proposer": registry.provision_protected(
                    "proposer", "synthetic", workspace, "proposal_submit"),
                "proposer_two": registry.provision_protected(
                    "proposer-two", "synthetic", workspace, "proposal_submit"),
                "reviewer": registry.provision_protected(
                    "reviewer", "synthetic", workspace, "proposal_review"),
                "reviewer_two": registry.provision_protected(
                    "reviewer-two", "synthetic", workspace, "proposal_review"),
            })
        port = _free_port()
        env = {"HOME": root, "PATH": "/usr/bin:/bin", "TMPDIR": root,
               "PYTHONNOUSERSITE": "1"}
        command = [sys.executable, "-m", "adapters.palimpsest_mcp_http",
                   "--db", str(db), "--namespace", namespace,
                   "--workspace", workspace, "--host", "127.0.0.1",
                   "--port", str(port)]
        if protected:
            command.append("--protected-review")
        process = subprocess.Popen(
            command, env=env, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True,
        )
        try:
            def raw_rpc(token):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(
                        "POST", "/mcp",
                        json.dumps({"jsonrpc": "2.0", "id": 1,
                                    "method": "tools/call",
                                    "params": {"name": "memory_health", "arguments": {}}}),
                        {"Authorization": "Bearer " + token,
                         "Content-Type": "application/json",
                         "Accept": "application/json, text/event-stream"},
                    )
                    response = conn.getresponse()
                    return response.status, response.read()
                finally:
                    conn.close()

            for _ in range(150):
                if process.poll() is not None:
                    detail = process.stderr.read()[-2000:] if process.stderr else ""
                    raise RuntimeError("protected fixture server exited: " + detail)
                try:
                    status, _ = raw_rpc("invalid")
                    break
                except ConnectionRefusedError:
                    time.sleep(0.1)
            else:
                raise TimeoutError("protected fixture server did not start")
            assert status in (401, 403), status
            status, body = raw_rpc(records["reader"]["token"])
            assert status == 200, (status, body)
            response = json.loads(body)
            assert "result" in response and not response["result"].get("isError"), response

            result = {
                "endpoint": f"http://127.0.0.1:{port}/mcp",
                "namespace": namespace,
                "workspace": workspace,
                "db": db,
                "protected": protected,
                "records": records,
            }
            for name, record in records.items():
                result[name] = record["token"]
            yield result
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if process.stderr:
                process.stderr.close()
