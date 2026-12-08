"""Explicit opt-in black-box CLI check against the disposable contract cluster."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from palimpsest.native_search_backends import NativeOpenSearchVectorStore

PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT", "")

@unittest.skipUnless(
    PORT,
    "requires explicit disposable cluster",
)
class AuditCliLiveTests(unittest.TestCase):
    def test_cli_signed_audit_requests(self):
        self.assertTrue(PORT.isascii() and PORT.isdecimal() and 1 <= int(PORT) <= 65535)
        suffix = uuid.uuid4().hex
        indexes = [
            "audit-cli-" + suffix + x for x in ("-authority", "-audit", "-credentials")
        ]
        authority, audit, registry = indexes
        backend = NativeOpenSearchVectorStore(f"http://127.0.0.1:{PORT}", authority, 2)
        root = backend._request("GET", "/", root=True)
        self.assertEqual(root.get("cluster_name"), "palimpsest-authority-contract-test")
        self.assertEqual(root.get("version", {}).get("distribution"), "opensearch")
        for index in indexes:
            b = NativeOpenSearchVectorStore(f"http://127.0.0.1:{PORT}", index, 2)
            template = "/_index_template/" + index
            self.addCleanup(
                b._request, "DELETE", template, root=True, allow_not_found=True
            )
            self.addCleanup(b._request, "DELETE", "", allow_not_found=True)
            b._request(
                "PUT",
                template,
                {
                    "index_patterns": [index],
                    "template": {"settings": {"number_of_replicas": 0}},
                },
                root=True,
            )

        class Embed(BaseHTTPRequestHandler):
            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                output = json.dumps(
                    {
                        "data": [
                            {"index": i, "embedding": [1.0, 0.0]}
                            for i in range(len(data["input"]))
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(output)))
                self.end_headers()
                self.wfile.write(output)

            def log_message(self, format, *args):
                pass

        embed = ThreadingHTTPServer(("127.0.0.1", 0), Embed)
        threading.Thread(target=embed.serve_forever, daemon=True).start()
        self.addCleanup(embed.server_close)
        self.addCleanup(embed.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            key = Ed25519PrivateKey.generate()
            private = key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            public = key.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            privpath, pubpath = (
                os.path.join(tmp, "private"),
                os.path.join(tmp, "public"),
            )
            with open(privpath, "wb") as f:
                f.write(private)
            os.chmod(privpath, 0o600)
            with open(pubpath, "wb") as f:
                f.write(public)
            env = os.environ.copy()
            env.update(
                {
                    "PALIMPSEST_OPENSEARCH_AUTHORITY_URL": f"http://127.0.0.1:{PORT}",
                    "PALIMPSEST_OPENSEARCH_AUTHORITY_INDEX": authority,
                    "PALIMPSEST_OPENSEARCH_AUTHORITY_DIMENSION": "2",
                    "REMOTE_GPU_EMBEDDING_URL": f"http://127.0.0.1:{embed.server_port}",
                    "REMOTE_GPU_EMBEDDING_MODEL": "synthetic",
                    "PALIMPSEST_AUDIT_SIGNING_KEY": privpath,
                    "PALIMPSEST_AUDIT_VERIFY_KEY": pubpath,
                }
            )
            command = [
                sys.executable,
                "-m",
                "adapters.palimpsest_mcp_http",
                "--storage-backend",
                "opensearch",
                "--namespace",
                "ns-" + suffix,
                "--workspace",
                "ws-" + suffix,
                "--authority-audit-index",
                audit,
                "--credential-registry-index",
                registry,
            ]

            def offline(*args):
                return subprocess.run(
                    command + list(args),
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=60,
                )

            init = offline("--initialize-authority")
            self.assertEqual(init.returncode, 0, init.stderr)
            boot = offline(
                "--bootstrap-admin",
                "--admin-agent",
                "synthetic",
                "--admin-deployment",
                "test",
            )
            self.assertEqual(boot.returncode, 0, boot.stderr)
            token = json.loads(boot.stdout)["token"]
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            proc = subprocess.Popen(
                [*command, "--port", str(port)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:

                def call(name, args=None):
                    body = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": name, "arguments": args or {}},
                        }
                    ).encode()
                    req = Request(
                        f"http://127.0.0.1:{port}/mcp",
                        data=body,
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                            "Authorization": "Bearer " + token,
                        },
                    )
                    with urlopen(req, timeout=10) as response:
                        return json.load(response)["result"]

                for _ in range(100):
                    if proc.poll() is not None:
                        self.fail("CLI failed at startup: " + proc.communicate()[1])
                    try:
                        first = call("memory_audit_verify")
                        break
                    except OSError:
                        time.sleep(0.1)
                else:
                    self.fail("CLI did not start")
                self.assertFalse(first.get("isError"), first)
                write = call(
                    "memory_remember",
                    {"content": "synthetic secret content", "source": "fixture"},
                )
                self.assertFalse(write.get("isError"), write)
                signed_result = call("memory_audit_checkpoint")
                self.assertFalse(signed_result.get("isError"), signed_result)
                signed = signed_result.get("structuredContent") or json.loads(
                    signed_result["content"][0]["text"]
                )
                verified = call("memory_audit_verify", {"checkpoint": signed})
                report = verified.get("structuredContent") or json.loads(
                    verified["content"][0]["text"]
                )
                self.assertTrue(report["valid"])
                self.assertTrue(report["anchored"])
                self.assertEqual(report["event_count"], 1)
                self.assertTrue(
                    call(
                        "memory_audit_verify",
                        {"checkpoint": signed, "public_key": "not-a-key"},
                    ).get("isError")
                )
            finally:
                proc.terminate()
                out, err = proc.communicate(timeout=20)
            self.assertNotIn(private.decode(), out + err)
            self.assertNotIn("synthetic secret content", out + err)
