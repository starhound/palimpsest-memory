"""Opt-in contract against the named disposable OpenSearch node only."""
import json
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_document_read import OpenSearchDocumentReader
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

    def test_document_search_refuses_incomplete_candidate_envelope_before_readback(self):
        reader = OpenSearchDocumentReader(self.backend, "synthetic", "test", "drive-source")
        owner = "connector-owner"
        documents = [{"external_id": key, "revision": "v1", "content": b"Synthetic citrine",
                      "mime_type": "text/plain", "title": key, "acl": [owner]}
                     for key in ("first", "second")]
        self.assertEqual(self.sync.sync(documents, principal=owner)["created"], 2)

        def search():
            return reader.search("citrine", principal=owner)

        self.assertCountEqual([row["external_id"] for row in search()], ["first", "second"])
        request = self.backend._request
        for damage in ({"timed_out": True}, {"terminated_early": True}, {"error": {}},
                       {"_shards": {"total": 2, "successful": 1, "skipped": 0, "failed": 0}}):
            delivered = []

            def partial(method, path, *args, **kwargs):
                response = request(method, path, *args, **kwargs)
                if method == "POST" and path.startswith("/_search"):
                    self.assertEqual(len(response["hits"]["hits"]), 2)
                    delivered.append(path)
                    return {**response, **damage}
                return response

            with self.subTest(damage=damage), patch.object(self.backend, "_request", side_effect=partial) as backend:
                with self.assertRaisesRegex(RuntimeError, "incomplete document candidate search"):
                    search()
                self.assertEqual(delivered, ["/_search?allow_partial_search_results=false"])
                self.assertFalse(any(call.args[1].startswith("/_doc/") for call in backend.call_args_list))
        self.assertCountEqual([row["external_id"] for row in search()], ["first", "second"])

    def test_document_search_filters_acl_before_candidate_limit(self):
        reader = OpenSearchDocumentReader(self.backend, "synthetic", "test", "drive-source")
        reader_name = "connector-reader"
        control = {"external_id": "control", "revision": "v1", "content": b"Synthetic citrine report",
                   "mime_type": "text/plain", "title": "Quarterly report", "acl": ["sync-owner", reader_name]}
        decoys = [{**control, "external_id": f"decoy-{i}", "title": "citrine", "acl": ["sync-owner"]}
                  for i in range(5)]
        self.assertEqual(self.sync.sync([control, *decoys], principal="sync-owner")["created"], 6)
        self.assertEqual([row["external_id"] for row in reader.search("quarterly", principal=reader_name, limit=1)],
                         ["control"])
        self.assertTrue(reader.search("citrine", principal="sync-owner", limit=1)[0]["external_id"].startswith("decoy-"))
        request = self.backend._request
        with patch.object(self.backend, "_request", wraps=request) as transport:
            rows = reader.search("citrine", principal=reader_name, limit=1)
        self.assertEqual([row["external_id"] for row in rows], ["control"])
        calls = [call for call in transport.call_args_list if call.args[1].startswith("/_doc/")]
        self.assertEqual(len(calls), 1)

    def test_sync_requires_a_bodyless_document_miss_before_create(self):
        principal = "connector-owner"
        item = {"external_id": "synthetic-doc", "revision": "v1", "content": b"Synthetic text",
                "mime_type": "text/plain", "title": "synthetic", "acl": [principal]}
        request = self.backend._request
        for damage in ({"_source": None}, {"fields": {}}, {"error": {}}):
            attempts = []

            def contradict_miss(method, path, *args, **kwargs):
                if method == "PUT" and path.startswith("/_create/"):
                    attempts.append(path)
                    raise AssertionError("unexpected document create")
                reply = request(method, path, *args, **kwargs)
                if method == "GET" and path.startswith("/_doc/"):
                    self.assertIs(reply["found"], False)
                    return {**reply, **damage}
                return reply

            with (self.subTest(damage=damage),
                  patch.object(self.backend, "_request", side_effect=contradict_miss)):
                with self.assertRaisesRegex(RuntimeError, "invalid document authority readback"):
                    self.sync.sync([item], principal=principal)
                self.assertEqual(attempts, [])
            self.assertEqual(request("GET", "/_count")["count"], 0)
        self.assertEqual(self.sync.sync([item], principal=principal)["created"], 1)
        self.assertEqual(self.sync.sync([item], principal=principal)["unchanged"], 1)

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

    def test_approved_local_git_connector_syncs_and_withdraws_live_documents(self):
        from palimpsest.knowledge_git import ApprovedGitRepositories
        from adapters.opensearch_local_git_sync import LocalGitOpenSearchAdapter

        principal = {"agent": "git-agent", "deployment": "live-fixture", "workspace": "test"}
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "approved-repository"
            repository.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=repository, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-q")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "user.name", "Synthetic Fixture")
            (repository / "approved.txt").write_text("live connector citrine", encoding="utf-8")
            git("add", "-A")
            git("commit", "-q", "-m", "synthetic fixture")
            first_commit = git("rev-parse", "HEAD")
            repositories = ApprovedGitRepositories({"approved-source": repository})
            adapter = LocalGitOpenSearchAdapter(
                repositories, self.sync, alias="approved-source", namespace="synthetic",
                workspace="test", source_id="drive-source", principal_scope=principal,
            )

            created = adapter.sync(principal=principal, ref="HEAD")
            self.assertEqual(created["created"], 1)
            reader = OpenSearchDocumentReader(self.backend, "synthetic", "test", "drive-source")
            principal_token = json.dumps(principal, sort_keys=True, separators=(",", ":"))
            rows = reader.search("connector citrine", principal=principal_token)
            self.assertEqual([(row["external_id"], row["source_revision"]) for row in rows],
                             [("approved.txt", first_commit)])

            (repository / "approved.txt").unlink()
            git("add", "-A")
            git("commit", "-q", "-m", "explicit fixture deletion")
            removed = adapter.sync(principal=principal, ref="HEAD", indexed_commit=first_commit)
            self.assertEqual(removed["deleted"], 1)
            self.assertEqual(reader.search("connector citrine", principal=principal_token), [])
