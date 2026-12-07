"""Opt-in approved local Git to document reader contract on disposable OpenSearch."""

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from adapters.opensearch_local_git_sync import LocalGitOpenSearchAdapter
from palimpsest.knowledge_git import ApprovedGitRepositories, GitRefreshError
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_document_read import OpenSearchDocumentReader
from palimpsest.opensearch_document_sync import OpenSearchDocumentSync

PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")
CLUSTER = "palimpsest-authority-contract-test"
SCOPE = ("synthetic-git-namespace", "synthetic-git-workspace", "synthetic-git-source")


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def document_id(path):
    return hashlib.sha256(canonical_json((*SCOPE, path)).encode("utf-8")).hexdigest()


@unittest.skipUnless(PORT, "requires disposable loopback OpenSearch")
class LiveLocalGitDocumentTests(unittest.TestCase):
    def setUp(self):
        self.assertEqual(PORT, "19273", "PALIMPSEST_TEST_OPENSEARCH_PORT must be exactly 19273")
        index = "palimpsest-local-git-doc-contract-" + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore("http://127.0.0.1:19273", index, 2, auth_mode="none")
        root = self.backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], CLUSTER)
        self.assertEqual(root["version"]["distribution"], "opensearch")
        self.assert_index_missing(self.backend._request("GET", "", allow_not_found=True))
        # Register before initialization so a partial setup cannot leak an index.
        # Document sync sets zero replicas itself; no index template is needed.
        self.addCleanup(self.delete_index, root["cluster_uuid"])
        self.sync = OpenSearchDocumentSync(self.backend, *SCOPE)
        self.sync.initialize()
        self.reader = OpenSearchDocumentReader(self.backend, *SCOPE)

        repo = tempfile.TemporaryDirectory(prefix=".local-git-doc-", dir=Path(__file__).resolve().parents[1])
        self.addCleanup(repo.cleanup)
        self.repo = Path(repo.name)
        self.git("init", "-q", "--template=")
        self.repositories = ApprovedGitRepositories({"approved-fixture": self.repo})
        self.owner = {"agent": "synthetic-owner", "deployment": "synthetic-deployment", "workspace": SCOPE[1]}
        self.denied = {**self.owner, "agent": "synthetic-denied"}
        self.owner_token = canonical_json(self.owner)
        self.denied_token = canonical_json(self.denied)

    def assert_index_missing(self, response):
        self.assertEqual(response["status"], 404)
        self.assertEqual(response["error"]["type"], "index_not_found_exception")
        self.assertEqual(response["error"]["index"], self.backend.index)

    def delete_index(self, cluster_uuid):
        root = self.backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], CLUSTER)
        self.assertEqual(root["cluster_uuid"], cluster_uuid)
        current = self.backend._request("GET", "", allow_not_found=True)
        if current.get("status") != 404:
            self.assertEqual(set(current), {self.backend.index})
            result = self.backend._request("DELETE", "")
            self.assertIs(result.get("acknowledged"), True)
        self.assert_index_missing(self.backend._request("GET", "", allow_not_found=True))

    def git(self, *args):
        result = subprocess.run(
            ["git", "-c", "user.name=Synthetic Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgSign=false", *args],
            cwd=self.repo,
            env={"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
            check=True, capture_output=True, text=True,
        )
        return result.stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def adapter(self, alias):
        return LocalGitOpenSearchAdapter(
            self.repositories, self.sync, alias=alias, namespace=SCOPE[0], workspace=SCOPE[1],
            source_id=SCOPE[2], principal_scope=self.owner,
        )

    def assert_counts(self, counts, **expected):
        self.assertEqual(counts, {
            **dict.fromkeys(("created", "updated", "unchanged", "stale", "deleted"), 0), **expected,
        })

    def test_approved_git_create_update_withdrawal_and_acl_reads(self):
        notes, retired = self.repo / "notes.txt", self.repo / "retired.txt"
        notes.write_text("Synthetic citrine record", encoding="utf-8")
        retired.write_text("Synthetic marigold record", encoding="utf-8")
        first = self.commit("Create fixture documents")
        notes_id, retired_id = document_id(notes.name), document_id(retired.name)
        ids = [notes_id, retired_id]
        adapter = self.adapter("approved-fixture")

        with self.assertRaisesRegex(GitRefreshError, "repository alias is not approved"):
            self.adapter("unapproved-fixture").sync(principal=self.owner)
        with self.assertRaises(PermissionError):
            adapter.sync(principal=self.denied)
        self.assertEqual(self.reader.read_by_ids(ids, principal=self.owner_token), [])

        self.assert_counts(adapter.sync(principal=self.owner), created=2)
        initial = self.reader.read_by_ids(ids, principal=self.owner_token)
        self.assertEqual([row["external_id"] for row in initial], [notes.name, retired.name])
        for row, content in zip(initial, ("Synthetic citrine record", "Synthetic marigold record"), strict=True):
            self.assertEqual((row["namespace"], row["workspace"], row["source_id"]), SCOPE)
            self.assertEqual(row["source_revision"], first)
            self.assertEqual(row["acl"], [self.owner_token])
            self.assertEqual(row["content"], content)
        self.assertEqual(self.reader.search("citrine", principal=self.owner_token), [initial[0]])
        self.assertEqual(self.reader.search("marigold", principal=self.owner_token), [initial[1]])
        self.assertEqual(self.reader.search("citrine", principal=self.denied_token), [])
        self.assertEqual(self.reader.read_by_ids(ids, principal=self.denied_token), [])

        notes.write_text("Synthetic sapphire record", encoding="utf-8")
        second = self.commit("Update notes only")
        self.assert_counts(adapter.sync(principal=self.owner, indexed_commit=first), updated=1)
        updated, unaffected = self.reader.read_by_ids(ids, principal=self.owner_token)
        self.assertEqual(updated["content"], "Synthetic sapphire record")
        self.assertEqual(updated["source_revision"], second)
        self.assertEqual(updated["revision_history"], [first])
        self.assertEqual(unaffected, initial[1])
        self.assertEqual(self.reader.search("sapphire", principal=self.owner_token), [updated])
        self.assertEqual(self.reader.search("citrine", principal=self.owner_token), [])
        self.assertEqual(self.reader.search("sapphire", principal=self.denied_token), [])

        retired.unlink()
        third = self.commit("Explicitly delete retired document")
        self.assert_counts(adapter.sync(principal=self.owner, indexed_commit=second), deleted=1)
        self.assertEqual(self.reader.read_by_ids(ids, principal=self.owner_token), [updated])
        self.assertEqual(self.reader.read_by_ids(ids, principal=self.denied_token), [])
        self.assertEqual(self.reader.search("marigold", principal=self.owner_token), [])
        self.assertEqual(self.reader.search("sapphire", principal=self.owner_token), [updated])

        # Read the stored tombstone to distinguish withdrawal from a hard delete.
        stored = self.backend._request("GET", f"/_doc/{retired_id}")
        self.assertIs(stored["found"], True)
        self.assertEqual((stored["_index"], stored["_id"]), (self.backend.index, retired_id))
        tombstone = stored["_source"]
        self.assertEqual(tombstone["external_id"], retired.name)
        self.assertEqual(tombstone["state"], "withdrawn")
        self.assertEqual(tombstone["source_revision"], third)
        self.assertEqual(tombstone["revision_history"], [first])
        self.assertEqual(tombstone["acl"], [self.owner_token])
        self.assertTrue({"content", "chunks", "title", "mime_type", "metadata"}.isdisjoint(tombstone))
