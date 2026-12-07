"""Opt-in contract against the named disposable OpenSearch node only."""
import os
import unittest
import uuid
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_document_sync import OpenSearchDocumentSync

PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")


@unittest.skipUnless(PORT, "requires disposable loopback OpenSearch")
class LiveDocumentSyncTests(unittest.TestCase):
    def setUp(self):
        if not PORT or not PORT.isascii() or not PORT.isdecimal() or not 1 <= int(PORT) <= 65535:
            self.fail("PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port")
        index = "palimpsest-doc-contract-" + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f"http://127.0.0.1:{int(PORT)}", index, 2)
        root = self.backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], "palimpsest-authority-contract-test")
        self.assertEqual(root["version"]["distribution"], "opensearch")
        template = "/_index_template/" + index
        self.addCleanup(self.backend._request, "DELETE", template, root=True, allow_not_found=True)
        result = self.backend._request("PUT", template, {
            "index_patterns": [index],
            "template": {"settings": {"number_of_replicas": 0}},
        }, root=True)
        self.assertIs(result.get("acknowledged"), True)
        self.addCleanup(self.backend._request, "DELETE", "", allow_not_found=True)
        self.sync = OpenSearchDocumentSync(self.backend, "synthetic", "test", "drive-source")
        self.sync.initialize()

    def test_native_sync_replay_revision_staleness_and_withdrawal(self):
        item = {"external_id": "synthetic-doc", "revision": "v1", "content": b"Approved synthetic text",
                "mime_type": "text/plain", "title": "synthetic", "acl": ["connector-owner"]}
        with patch("sqlite3.connect", side_effect=AssertionError("document authority must not open SQLite")):
            self.assertEqual(self.sync.sync([item], principal="connector-owner")["created"], 1)
            self.assertEqual(self.sync.sync([item], principal="connector-owner")["unchanged"], 1)
            newer = {**item, "revision": "v2", "content": b"Revised approved synthetic text"}
            self.assertEqual(self.sync.sync([newer], principal="connector-owner")["updated"], 1)
            self.assertEqual(self.sync.sync([item], principal="connector-owner")["stale"], 1)
            tombstone = {"external_id": "synthetic-doc", "revision": "v3", "deleted": True,
                         "acl": ["connector-owner"]}
            self.assertEqual(self.sync.sync([tombstone], principal="connector-owner")["deleted"], 1)
            ident = __import__("hashlib").sha256(
                __import__("json").dumps(["synthetic", "test", "drive-source", "synthetic-doc"],
                                          ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            stored = self.backend._request("GET", "/_doc/" + ident)["_source"]
            self.assertEqual(stored["state"], "withdrawn")
            self.assertNotIn("content", stored)
