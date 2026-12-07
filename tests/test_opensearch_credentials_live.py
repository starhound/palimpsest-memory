"""Opt-in contract tests against the disposable OpenSearch node."""
import os
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from palimpsest.security import AuthenticationError, RoleError

_PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")


@unittest.skipUnless(_PORT, "requires an explicit disposable loopback OpenSearch port")
class LiveOpenSearchCredentialTests(unittest.TestCase):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail("PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port")
        self.index = "palimpsest-credentials-" + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f"http://127.0.0.1:{int(_PORT)}", self.index, 2)
        root = self.backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], "palimpsest-authority-contract-test")
        self.assertEqual(root["version"]["distribution"], "opensearch")
        template_path = "/_index_template/" + self.index
        self.addCleanup(self.backend._request, "DELETE", template_path, root=True, allow_not_found=True)
        result = self.backend._request("PUT", template_path, {
            "index_patterns": [self.index],
            "template": {"settings": {"number_of_replicas": 0}},
        }, root=True)
        self.assertIs(result.get("acknowledged"), True)
        self.addCleanup(self.backend._request, "DELETE", "", allow_not_found=True)
        self.registry = OpenSearchCredentialRegistry(self.backend, "synthetic", "workspace-a")
        self.registry.initialize()
        self.admin_data = self.registry.provision("control", "test", "workspace-a", "admin", token="admin-token")
        self.admin = self.registry.authenticate("admin-token", workspace="workspace-a")

    def test_receipts_hashes_rotation_replay_revoke_and_scope(self):
        created = self.registry.provision("worker", "test", "workspace-a", "agent", token="old-token")
        self.assertNotIn("old-token", str(self.backend._request("GET", "/_search", {
            "query": {"match_all": {}}, "size": 100,
        })))
        self.assertEqual(self.registry.authenticate("old-token").role, "agent")
        with self.assertRaises(AuthenticationError):
            self.registry.authenticate("old-token", workspace="workspace-b")
        with self.assertRaises(RoleError):
            self.registry.rotate(created["credential_id"], actor=self.registry.authenticate("old-token"))
        rotated = self.registry.rotate(created["credential_id"], actor=self.admin)
        with self.assertRaises(AuthenticationError):
            self.registry.authenticate("old-token")
        self.assertEqual(self.registry.authenticate(rotated["token"]).agent, "worker")
        with self.assertRaises(ValueError):
            self.registry.rotate(created["credential_id"], actor=self.admin)
        self.registry.revoke(rotated["credential_id"], actor=self.admin)
        with self.assertRaises(AuthenticationError):
            self.registry.authenticate(rotated["token"])
        listed = self.registry.list(actor=self.admin)
        self.assertTrue(any(row["credential_id"] == created["credential_id"] and row["rotated_at"]
                            for row in listed["results"]))

    def test_authentication_reads_current_role_from_authoritative_document(self):
        created = self.registry.provision("role-worker", "test", "workspace-a", "agent", token="role-token")
        doc = self.registry._read(("role-worker", "test"))
        self.assertIsNotNone(doc)
        updated = {**doc["_source"], "role": "read-write"}
        self.registry._write(("role-worker", "test"), updated, doc)
        principal = self.registry.authenticate("role-token")
        self.assertEqual(principal.credential_id, created["credential_id"])
        self.assertEqual(principal.role, "read-write")

    def test_concurrent_rotation_has_one_winner(self):
        created = self.registry.provision("racer", "test", "workspace-a", "read-write", token="race-token")
        barrier = Barrier(2)
        def rotate():
            barrier.wait(timeout=10)
            try:
                return self.registry.rotate(created["credential_id"], actor=self.admin)
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: rotate(), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        with self.assertRaises(AuthenticationError):
            self.registry.authenticate("race-token")


if __name__ == "__main__":
    unittest.main()
