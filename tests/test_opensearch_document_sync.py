import copy
import unittest

from palimpsest.native_search_backends import NativeOpenSearchVectorStore, WriteConflict
from palimpsest.opensearch_document_sync import OpenSearchDocumentSync


class Backend:
    index = "document-fixture"
    dimension = 2
    vector_field = "vector"
    _lifecycle_ack = NativeOpenSearchVectorStore._lifecycle_ack

    def __init__(self):
        self.mapping = None
        self.docs = {}
        self.seq = 0

    def _request(self, method, path, body=None, **kwargs):
        route, _, query = path.partition("?")
        if route == "/":
            return {"cluster_uuid": "fixture", "version": {"distribution": "opensearch"}}
        if route == "":
            if method == "PUT":
                self.mapping = copy.deepcopy(body["mappings"])
                return {"acknowledged": True}
            if self.mapping is None:
                return {"status": 404, "error": {"type": "index_not_found_exception"}}
            return {self.index: {"mappings": copy.deepcopy(self.mapping), "aliases": {},
                                 "settings": {"index": {"uuid": "index", "knn": "true",
                                                          "knn.derived_source.enabled": "false"}}}}
        if route.startswith("/_doc/") or route.startswith("/_create/"):
            kind, ident = route.strip("/").split("/")
            old = self.docs.get(ident)
            if method == "GET":
                return copy.deepcopy(old or {"_id": ident, "_index": self.index, "found": False})
            if old and (kind == "_create" or f'if_seq_no={old["_seq_no"]}' not in query):
                raise WriteConflict("conflict")
            row = {"found": True, "_id": ident, "_index": self.index, "_source": copy.deepcopy(body),
                   "_seq_no": self.seq, "_primary_term": 1}
            self.seq += 1
            self.docs[ident] = row
            return {"result": "updated" if old else "created", "_index": self.index, "_id": ident,
                    "_seq_no": row["_seq_no"], "_primary_term": 1,
                    "_shards": {"failed": 0, "total": 1, "successful": 1}}
        raise AssertionError(path)


class DocumentSyncTests(unittest.TestCase):
    def setUp(self):
        self.backend = Backend()
        self.sync = OpenSearchDocumentSync(self.backend, "n", "w", "source-1")
        self.sync.initialize()

    def item(self, revision="r1", content="Approved local document"):
        return {"external_id": "doc-1", "revision": revision, "content": content,
                "title": "doc", "mime_type": "text/plain", "acl": ["agent-a"]}

    def test_sync_is_scoped_validated_and_replay_is_idempotent(self):
        first = self.sync.sync([self.item()], principal="agent-a")
        replay = self.sync.sync([self.item()], principal="agent-a")
        self.assertEqual(first, {"created": 1, "updated": 0, "unchanged": 0, "stale": 0, "deleted": 0})
        self.assertEqual(replay, {"created": 0, "updated": 0, "unchanged": 1, "stale": 0, "deleted": 0})
        self.assertEqual(len(self.backend.docs), 1)
        row = next(iter(self.backend.docs.values()))["_source"]
        self.assertEqual((row["namespace"], row["workspace"], row["source_id"]), ("n", "w", "source-1"))

    def test_replay_rejects_document_with_corrupt_readback(self):
        for field, value in (("content", "other content"), ("acl", ["other-reader"]),
                             ("chunks", []), ("title", "other title"),
                             ("external_id", "other document")):
            with self.subTest(field=field):
                self.backend.docs.clear()
                self.sync.sync([self.item()], principal="agent-a")
                row = next(iter(self.backend.docs.values()))["_source"]
                row[field] = value
                with self.assertRaisesRegex(RuntimeError, "invalid document authority readback"):
                    self.sync.sync([self.item()], principal="agent-a")

    def test_rejects_unapproved_principal_and_invalid_item_before_mutation(self):
        with self.assertRaises(PermissionError):
            self.sync.sync([self.item()], principal="agent-b")
        bad = self.item()
        bad["revision"] = ""
        with self.assertRaises(ValueError):
            self.sync.sync([bad], principal="agent-a")
        self.assertEqual(self.backend.docs, {})

    def test_new_revision_replaces_and_old_revision_is_explicitly_stale(self):
        self.sync.sync([self.item()], principal="agent-a")
        updated = self.sync.sync([self.item("r2", "Changed content")], principal="agent-a")
        old = self.sync.sync([self.item("r1")], principal="agent-a")
        self.assertEqual(updated["updated"], 1)
        self.assertEqual(updated["unchanged"], 0)
        self.assertEqual(updated["stale"], 0)
        self.assertEqual(old["stale"], 1)
        row = next(iter(self.backend.docs.values()))["_source"]
        self.assertEqual((row["source_revision"], row["state"], row["content"]), ("r2", "active", "Changed content"))

    def test_explicit_delete_suppresses_prior_content(self):
        self.sync.sync([self.item()], principal="agent-a")
        result = self.sync.sync([{"external_id": "doc-1", "revision": "r2", "deleted": True,
                                  "acl": ["agent-a"]}], principal="agent-a")
        row = next(iter(self.backend.docs.values()))["_source"]
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(row["state"], "withdrawn")
        self.assertNotIn("content", row)
