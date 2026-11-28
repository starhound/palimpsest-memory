"""Exercise the actual browser bridge with isolated synthetic backend identities."""

import http.cookiejar
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from adapters.local_ui import Backend, SettingsRefusal, Viewer


class SyntheticBackend:
    def __init__(self, name):
        self.name = name
        self.calls = []
        self.refusal = None

    def workspace(self, operation, args):
        self.calls.append((operation, args))
        if self.refusal:
            raise SettingsRefusal(self.refusal)
        return {"identity": self.name, "sources": []}

    def read(self, operation, args):
        self.calls.append((operation, args))
        return {
            "results": [{"id": self.name, "content": "Synthetic owner-scoped memory"}]
        }


class WorkspaceBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.reader, self.manager = (
            SyntheticBackend("reader"),
            SyntheticBackend("manager"),
        )
        self.server = Viewer(
            0,
            self.reader,
            Path(self.temp.name) / "code",
            admin_backend=self.manager,
            admin_code_file=Path(self.temp.name) / "manage",
        )
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

    def post(self, path, body):
        request = urllib.request.Request(
            self.origin + path,
            json.dumps(body).encode(),
            {
                "Content-Type": "application/json",
                "Origin": self.origin,
                "X-Palimpsest-UI": "1",
            },
        )
        try:
            response = self.client.open(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.code, json.load(response)

    def login(self):
        self.assertEqual(self.post("/api/login", {"code": self.server.code})[0], 200)

    def test_write_requires_management_and_reads_follow_management_identity(self):
        body = {"operation": "source_list", "args": {}}
        self.assertEqual(self.post("/api/knowledge", body)[0], 401)
        self.login()
        status, result = self.post("/api/knowledge", body)
        self.assertEqual(
            (status, result["identity"], result["can_manage"]), (200, "reader", False)
        )
        history = {"operation": "source_refresh_history", "args": {"source_id": "source-1"}}
        history_status, history_result = self.post("/api/knowledge", history)
        self.assertEqual((history_status, history_result["identity"], history_result["can_manage"]), (200, "reader", False))
        self.assertEqual(self.reader.calls[-1], ("source_refresh_history", {"source_id": "source-1"}))
        write = {"operation": "source_register", "args": {"label": "Test upload"}}
        self.assertEqual(self.post("/api/knowledge", write)[0], 403)
        self.assertEqual(self.manager.calls, [])
        self.assertEqual(
            self.post("/api/admin-login", {"code": self.server.admin_code})[0], 200
        )
        self.assertEqual(self.post("/api/knowledge", write)[0], 200)
        self.assertEqual(self.post("/api/knowledge", body)[1]["identity"], "manager")
        search_status, search_result = self.post("/api/search", {"query": "owner"})
        self.assertEqual(search_status, 200)
        self.assertEqual(search_result["results"][0]["id"], "manager")
        self.assertNotIn("effective_search_scope", search_result)
        self.assertEqual(len(self.reader.calls), 2)
        self.assertEqual(
            self.manager.calls[-1],
            ("search_hybrid", {"query": "owner", "limit": 20, "prefetch": True}),
        )
        self.post("/api/logout", {})
        self.assertEqual(self.post("/api/knowledge", body)[0], 401)

    def test_disconnect_reviews_are_reads_and_apply_requires_management(self):
        self.login()
        previews = (
            ("source_disconnect_preview", {"source_id": "source-1"}),
            ("source_account_disconnect_preview", {"account_id": "account-1"}),
        )
        writes = (
            (
                "source_disconnect_apply",
                {
                    "source_id": "source-1",
                    "expected_generation": 1,
                    "preview_sha256": "a" * 64,
                },
            ),
            (
                "source_account_disconnect",
                {"account_id": "account-1", "preview_sha256": "b" * 64},
            ),
            (
                "source_access_apply",
                {"source_id": "source-1", "expected_generation": 1, "acl": []},
            ),
        )
        for operation, args in previews:
            status, result = self.post(
                "/api/knowledge", {"operation": operation, "args": args}
            )
            self.assertEqual((status, result["identity"]), (200, "reader"))
        for operation, args in writes:
            self.assertEqual(
                self.post("/api/knowledge", {"operation": operation, "args": args})[0],
                403,
            )
        self.assertEqual(self.manager.calls, [])
        self.assertEqual(
            self.post("/api/admin-login", {"code": self.server.admin_code})[0], 200
        )
        for operation, args in previews + writes:
            status, result = self.post(
                "/api/knowledge", {"operation": operation, "args": args}
            )
            self.assertEqual((status, result["identity"]), (200, "manager"))

    def test_expired_management_uses_reader_and_does_not_reuse_private_inventory(self):
        self.login()
        self.assertEqual(
            self.post("/api/admin-login", {"code": self.server.admin_code})[0], 200
        )
        status, result = self.post("/api/search", {"query": "owner"})
        self.assertEqual((status, result["results"][0]["id"]), (200, "manager"))
        with self.server.lock:
            self.server.admin_sessions.clear()
        status, result = self.post("/api/search", {"query": "owner"})
        self.assertEqual((status, result["results"][0]["id"]), (200, "reader"))
        expected_search = (
            "search_hybrid",
            {"query": "owner", "limit": 20, "prefetch": True},
        )
        self.assertEqual(self.manager.calls[-1], expected_search)
        self.assertEqual(self.reader.calls[-1], expected_search)

    def test_no_generic_dispatch_identity_override_or_unreviewed_approval(self):
        self.login()
        for path, operation, args in [
            ("/api/knowledge", "source_sync", {}),
            ("/api/knowledge", "remember", {}),
            ("/api/knowledge", "source_list", {"principal": "manager"}),
            ("/api/review", "candidate_approve", {"id": "x"}),
            ("/api/review", "source_register", {}),
        ]:
            self.assertEqual(
                self.post(path, {"operation": operation, "args": args})[0], 400
            )
        self.assertEqual(self.reader.calls, [])
        self.assertEqual(self.manager.calls, [])
        backend = Backend("http://127.0.0.1:15400", "synthetic-unused")
        with self.assertRaises(ValueError):
            backend.workspace("remember", {})

    def test_conflict_and_unavailability_are_not_empty_success(self):
        self.login()
        body = {"operation": "source_list", "args": {}}
        self.reader.refusal = 409
        status, result = self.post("/api/knowledge", body)
        self.assertEqual((status, result["code"]), (409, "conflict"))
        self.reader.refusal = 413
        self.assertEqual(self.post("/api/knowledge", body)[0], 413)


if __name__ == "__main__":
    unittest.main()
