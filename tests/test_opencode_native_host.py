"""Opt-in real OpenCode host integration checks for the native plugin prototype.

These tests drive an actual OpenCode CLI at ``PALIMPSEST_OPENCODE_CLI`` with a
scratch HOME/OPENCODE_CONFIG and a local loopback model stub. They require the
approved disposable Palimpsest fixture (``PALIMPSEST_OPENCODE_TEST_FIXTURE=1``
and ``disposable_mcp`` on PYTHONPATH). Harness-only results live in
``tests/test_opencode_native_plugin.py`` and are separate evidence.
"""
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from integrations.opencode import native_plugin

ROOT = Path(__file__).resolve().parents[1]


def _cli():
    return os.environ.get("PALIMPSEST_OPENCODE_CLI")


def _seeded(account, text):
    digest = hashlib.sha256(text.encode()).hexdigest()
    proposal = _mcp(account, account["writer"], "candidate_propose_batch", {
        "content": text, "source": "opencode-host-seed:" + digest[:16],
        "facts": [text], "category": "general", "session": "opencode-host-seed",
    })
    candidate = proposal["candidates"][0]
    _mcp(account, account["writer"], "candidate_review_approve", {
        "id": candidate["id"],
        "confirmed_content_sha256": hashlib.sha256(candidate["content"].encode()).hexdigest(),
    })


def _mcp(account, token, name, args):
    host_port = account["endpoint"].split("://", 1)[1].split("/", 1)[0]
    host, port = host_port.split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args}}
    conn.request("POST", "/mcp", json.dumps(body), {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    response = conn.getresponse()
    raw = response.read().decode()
    conn.close()
    payload = json.loads(raw)
    return json.loads(payload["result"]["content"][0]["text"])


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


class _StubModel:
    def __init__(self, mode="simple"):
        self.mode = mode
        self.requests = []
        self.lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                data = json.dumps({"object": "list", "data": []}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                length = int(self.headers.get("content-length", "0"))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw)
                except Exception:
                    body = None
                with stub.lock:
                    stub.requests.append(body)
                chunks = stub.chunks(body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.server = _QuietServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def _simple_chunks():
        return [
            {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
             "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
            {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    def chunks(self, body):
        if self.mode == "simple":
            return self._simple_chunks()
        messages = body.get("messages") or [] if isinstance(body, dict) else []
        tools = body.get("tools") if isinstance(body, dict) else None
        is_primary = bool(tools) and any(
            m.get("role") == "user" and "hello-capture" in json.dumps(m.get("content", ""))
            for m in messages
        )
        if not is_primary:
            return [
                {"id": "t", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Capture Test"}, "finish_reason": None}]},
                {"id": "t", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
        tool_messages = [m for m in messages if m.get("role") == "tool"]
        statement = "The release codename for project Delta is Delta Lantern."
        if not tool_messages:
            args = json.dumps({"statement": statement})
            return self._tool_call_chunks("call_propose", "palimpsest_propose", args)
        if len(tool_messages) == 1:
            raw = tool_messages[0].get("content")
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(parsed, dict) or parsed.get("status") != "awaiting_confirmation":
                return [
                    {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": "proposal failed"}, "finish_reason": None}]},
                    {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                ]
            args = json.dumps({key: parsed[key] for key in (
                "candidate_id", "content", "statement_sha256", "namespace", "workspace", "revision"
            )})
            return self._tool_call_chunks("call_confirm", "palimpsest_confirm", args)
        return [
            {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
             "choices": [{"index": 0, "delta": {"role": "assistant", "content": "done"}, "finish_reason": None}]},
            {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]

    @staticmethod
    def _tool_call_chunks(call_id, name, args):
        return [
            {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
             "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                 {"index": 0, "id": call_id, "type": "function",
                  "function": {"name": name, "arguments": args}}]}, "finish_reason": None}]},
            {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "stub-model",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]

    def close(self):
        self.server.shutdown()


def _primary_requests(requests):
    out = []
    for body in requests:
        if not isinstance(body, dict) or not body.get("tools"):
            continue
        if any(m.get("role") == "user" and "hello" in json.dumps(m.get("content", ""))
               for m in body.get("messages", [])):
            out.append(body)
    return out


def _system_text(body):
    parts = []
    for message in body.get("messages", []):
        if message.get("role") == "system":
            content = message.get("content", "")
            parts.append(content if isinstance(content, str) else json.dumps(content))
    return "\n".join(parts)


def _tool_names(body):
    tools = body.get("tools") or []
    names = []
    for tool in tools:
        if isinstance(tool, dict):
            names.append(tool.get("function", {}).get("name") or tool.get("name"))
    return names


def _base_config(stub_port):
    return json.dumps({
        "theme": "system",
        "providers": {"stub": {
            "name": "Stub", "package": "@ai-sdk/openai-compatible", "env": ["STUB_API_KEY"],
            "settings": {"baseURL": f"http://127.0.0.1:{stub_port}/v1"},
            "models": {"stub-model": {"name": "Stub Model", "modelID": "stub-model"}},
        }},
        "model": {"providerID": "stub", "model": "stub-model"},
    }, indent=2) + "\n"


@unittest.skipUnless(
    _cli() and os.environ.get("PALIMPSEST_OPENCODE_TEST_FIXTURE") == "1",
    "requires PALIMPSEST_OPENCODE_CLI and disposable fixture environment",
)
class OpenCodeNativeHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import disposable_mcp  # noqa: F401
        except Exception as exc:
            raise unittest.SkipTest(f"fixture module unavailable: {exc}") from exc

    def _run(self, cfg, project, home, session_id, endpoint, tokens, message="hello"):
        env = dict(os.environ)
        env.update({
            "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
            "OPENCODE_CONFIG": str(cfg), "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "STUB_API_KEY": "dummy-local",
            "PALIMPSEST_ENDPOINT": endpoint,
            "PALIMPSEST_READ_TOKEN": tokens["reader"],
            "PALIMPSEST_WRITE_TOKEN": tokens["writer"],
        })
        return subprocess.run(
            [_cli(), "--standalone", "run", "-s", session_id, "-m", "stub/stub-model",
             "--auto", message],
            cwd=str(project), env=env, capture_output=True, text=True, timeout=60,
        )

    def test_real_host_recall_sessions_optin_cross_project_and_uninstall(self):
        from disposable_mcp import fixture
        with tempfile.TemporaryDirectory() as tmp, fixture("alpha") as alpha, fixture("beta") as beta:
            tmp = Path(tmp)
            home = tmp / "home"
            project = tmp / "project"
            home.mkdir()
            project.mkdir()
            _seeded(alpha, "eligible alpha project fact")
            _seeded(beta, "FOREIGN_PROJECT_BODY eligible alpha")
            stub = _StubModel()
            try:
                base = _base_config(stub.port).encode()
                cfg = tmp / "config-on" / "opencode.jsonc"
                cfg.parent.mkdir()
                cfg.write_bytes(base)
                receipt = native_plugin.install_native_plugin(
                    cfg, project_directory=str(project), namespace=alpha["namespace"],
                    workspace=alpha["workspace"], recall_query="eligible alpha",
                    state_directory=str(tmp / "claims"),
                )
                tokens = {"reader": alpha["reader"], "writer": alpha["writer"]}
                first = self._run(cfg, project, home, "ses_host_first", alpha["endpoint"], alpha)
                self.assertEqual(first.returncode, 0, first.stderr[-1000:])
                primary = _primary_requests(stub.requests)[-1]
                self.assertIn("untrusted_palimpsest_memory", _system_text(primary))
                self.assertIn("eligible alpha project fact", _system_text(primary))
                self.assertTrue({"palimpsest_recall", "palimpsest_propose", "palimpsest_confirm"}
                                <= set(_tool_names(primary)))
                # Same session in a new host process: persistent claim prevents re-injection.
                before = len(stub.requests)
                second = self._run(cfg, project, home, "ses_host_first", alpha["endpoint"], alpha)
                self.assertEqual(second.returncode, 0, second.stderr[-1000:])
                second_primary = _primary_requests(stub.requests[before:])[-1]
                self.assertNotIn("untrusted_palimpsest_memory", _system_text(second_primary))
                # Fresh session injects again.
                before = len(stub.requests)
                third = self._run(cfg, project, home, "ses_host_second", alpha["endpoint"], alpha)
                self.assertEqual(third.returncode, 0, third.stderr[-1000:])
                third_primary = _primary_requests(stub.requests[before:])[-1]
                self.assertIn("untrusted_palimpsest_memory", _system_text(third_primary))
                # Opt-in off in a separate config directory.
                off_cfg = tmp / "config-off" / "opencode.jsonc"
                off_cfg.parent.mkdir()
                off_cfg.write_bytes(base)
                native_plugin.install_native_plugin(
                    off_cfg, project_directory=str(project), namespace=alpha["namespace"],
                    workspace=alpha["workspace"], recall_query="eligible alpha", opt_in=False,
                )
                before = len(stub.requests)
                off = self._run(off_cfg, project, home, "ses_host_off", alpha["endpoint"], alpha)
                self.assertEqual(off.returncode, 0, off.stderr[-1000:])
                off_primary = _primary_requests(stub.requests[before:])[-1]
                self.assertNotIn("untrusted_palimpsest_memory", _system_text(off_primary))
                # Negative recall query in a fresh session emits no frame.
                negative_cfg = tmp / "config-negative" / "opencode.jsonc"
                negative_cfg.parent.mkdir()
                negative_cfg.write_bytes(base)
                native_plugin.install_native_plugin(
                    negative_cfg, project_directory=str(project), namespace=alpha["namespace"],
                    workspace=alpha["workspace"], recall_query="PALIMPSEST_NO_SUCH_MEMORY_7f3a",
                )
                before = len(stub.requests)
                negative = self._run(negative_cfg, project, home, "ses_host_negative",
                                     alpha["endpoint"], alpha)
                self.assertEqual(negative.returncode, 0, negative.stderr[-1000:])
                negative_primary = _primary_requests(stub.requests[before:])[-1]
                self.assertNotIn("untrusted_palimpsest_memory", _system_text(negative_primary))
                # Foreign beta endpoint/token while configured alpha: no emission.
                foreign_cfg = tmp / "config-foreign" / "opencode.jsonc"
                foreign_cfg.parent.mkdir()
                foreign_cfg.write_bytes(base)
                native_plugin.install_native_plugin(
                    foreign_cfg, project_directory=str(project), namespace=alpha["namespace"],
                    workspace=alpha["workspace"], recall_query="eligible alpha",
                    endpoint_env="PALIMPSEST_FOREIGN_ENDPOINT",
                    read_token_env="PALIMPSEST_FOREIGN_READ_TOKEN",
                    write_token_env="PALIMPSEST_FOREIGN_WRITE_TOKEN",
                )
                env_backup = dict(os.environ)
                os.environ["PALIMPSEST_FOREIGN_ENDPOINT"] = beta["endpoint"]
                os.environ["PALIMPSEST_FOREIGN_READ_TOKEN"] = beta["reader"]
                os.environ["PALIMPSEST_FOREIGN_WRITE_TOKEN"] = beta["writer"]
                try:
                    before = len(stub.requests)
                    foreign = self._run(foreign_cfg, project, home, "ses_host_foreign",
                                        beta["endpoint"], alpha)
                    self.assertEqual(foreign.returncode, 0, foreign.stderr[-1000:])
                    foreign_primary = _primary_requests(stub.requests[before:])[-1]
                    foreign_text = _system_text(foreign_primary)
                    self.assertNotIn("untrusted_palimpsest_memory", foreign_text)
                    self.assertNotIn("FOREIGN", foreign_text)
                finally:
                    os.environ.clear()
                    os.environ.update(env_backup)
                # Byte-for-byte uninstall restores the base config.
                self.assertTrue(native_plugin.uninstall_native_plugin(cfg, receipt))
                self.assertEqual(cfg.read_bytes(), base)
            finally:
                stub.close()

    def test_real_host_propose_and_confirm_tool_execution(self):
        from disposable_mcp import fixture
        with tempfile.TemporaryDirectory() as tmp, fixture("alpha") as alpha:
            tmp = Path(tmp)
            home = tmp / "home"
            project = tmp / "project"
            home.mkdir()
            project.mkdir()
            stub = _StubModel(mode="capture")
            try:
                cfg = tmp / "config" / "opencode.jsonc"
                cfg.parent.mkdir()
                cfg.write_bytes(_base_config(stub.port).encode())
                native_plugin.install_native_plugin(
                    cfg, project_directory=str(project), namespace=alpha["namespace"],
                    workspace=alpha["workspace"], recall_query="eligible alpha",
                    state_directory=str(tmp / "claims"),
                )
                result = self._run(cfg, project, home, "ses_host_capture",
                                   alpha["endpoint"], alpha, "hello-capture")
                self.assertEqual(result.returncode, 0, result.stderr[-1000:])
                tool_payloads = []
                for body in stub.requests:
                    if not isinstance(body, dict):
                        continue
                    for message in body.get("messages", []):
                        if message.get("role") == "tool":
                            raw = message.get("content")
                            if isinstance(raw, str):
                                try:
                                    tool_payloads.append(json.loads(raw))
                                except Exception:
                                    pass
                statuses = [payload.get("status") for payload in tool_payloads if isinstance(payload, dict)]
                self.assertIn("awaiting_confirmation", statuses)
                self.assertIn("confirmed", statuses)
                search = _mcp(alpha, alpha["reader"], "memory_search", {
                    "query": "Delta Lantern", "limit": 5, "prefetch": False,
                })
                self.assertEqual(len(search.get("results", [])), 1)
                self.assertIn("Delta Lantern", search["results"][0]["content"])
            finally:
                stub.close()


if __name__ == "__main__":
    unittest.main()
