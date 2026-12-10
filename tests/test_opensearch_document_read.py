import copy
import hashlib
import json
import unittest

from palimpsest.opensearch_document_read import OpenSearchDocumentReader


class Backend:
    index = "document-fixture"

    def __init__(self):
        self.docs = {}
        self.search_hits = []
        self.reads = []

    def _request(self, method, path, body=None, **kwargs):
        if path.startswith("/_search"):
            self.search_body = copy.deepcopy(body)
            return {"timed_out": False, "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
                    "hits": {"hits": copy.deepcopy(self.search_hits)}}
        if path.startswith("/_doc/"):
            ident = path.rsplit("/", 1)[-1]
            self.reads.append(ident)
            return copy.deepcopy(self.docs.get(ident, {
                "_index": self.index, "_id": ident, "found": False,
            }))
        raise AssertionError(path)


class OpenSearchDocumentReaderTests(unittest.TestCase):
    def setUp(self):
        self.backend = Backend()
        self.reader = OpenSearchDocumentReader(self.backend, "n", "w", "source")

    @staticmethod
    def ident(external):
        payload = json.dumps(["n", "w", "source", external], ensure_ascii=False,
                             sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()

    @classmethod
    def row(cls, external, *, state="active", acl=None, content="needle body", revision="r2"):
        acl = acl or ["alice"]
        row = {"namespace": "n", "workspace": "w", "source_id": "source",
               "external_id": external, "source_revision": revision,
               "revision_history": ["r1"], "state": state,
               "content": content, "title": "needle title", "mime_type": "text/plain",
               "metadata": {}, "chunks": [], "acl": acl}
        packed = json.dumps((content, row["title"], row["mime_type"], acl, {}),
                            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        row["content_hash"] = hashlib.sha256(packed.encode("utf-8")).hexdigest()
        ident = cls.ident(external)
        return {"_index": "document-fixture", "_id": ident, "found": True,
                "_seq_no": 1, "_primary_term": 1, "_source": row}

    def test_search_rereads_scoped_rows_and_excludes_withdrawn_and_unauthorized(self):
        allowed, private, withdrawn, other = map(self.ident, ("allowed", "private", "withdrawn", "other-scope"))
        self.backend.search_hits = [{"_id": allowed}, {"_id": private},
                                    {"_id": withdrawn}, {"_id": other}]
        self.backend.docs = {allowed: self.row("allowed"),
                             private: self.row("private", acl=["bob"]),
                             withdrawn: self.row("withdrawn", state="withdrawn", content=""),
                             other: self.row("other-scope")}
        self.backend.docs[other]["_source"]["workspace"] = "elsewhere"

        result = self.reader.search("needle", principal="alice")

        self.assertEqual([item["external_id"] for item in result], ["allowed"])
        self.assertEqual(self.backend.reads, [allowed, private, withdrawn, other])
        self.assertEqual(self.backend.search_body["query"]["bool"]["filter"], [
            {"term": {"namespace": "n"}}, {"term": {"workspace": "w"}},
            {"term": {"source_id": "source"}}, {"term": {"state": "active"}},
            {"term": {"acl": "alice"}},
        ])

    def test_search_rejects_candidate_hit_without_id_and_deduplicates_ids(self):
        ok = self.ident("ok")
        self.backend.search_hits = [{"_id": ok}, {"_id": ok}, {"_source": {}}]
        self.backend.docs = {ok: self.row("ok")}
        self.assertEqual(len(self.reader.search("needle", principal="alice")), 1)
        self.assertEqual(self.backend.reads, [ok])

    def test_read_by_ids_returns_only_authorized_current_active_rows(self):
        ok, private, gone = map(self.ident, ("ok", "private", "gone"))
        self.backend.docs = {ok: self.row("ok"),
                             private: self.row("private", acl=["bob"]),
                             gone: self.row("gone", state="withdrawn", content="")}
        result = self.reader.read_by_ids([ok, private, gone, self.ident("missing")], principal="alice")
        self.assertEqual([item["external_id"] for item in result], ["ok"])

    def test_payload_or_acl_hash_mismatch_is_not_returned(self):
        ident = self.ident("tampered")
        self.backend.docs[ident] = self.row("tampered")
        self.backend.docs[ident]["_source"]["content"] = "forged payload"
        self.assertEqual(self.reader.read_by_ids([ident], principal="alice"), [])

    def test_invalid_principal_query_and_bounds_fail_before_backend_access(self):
        with self.assertRaises(ValueError):
            self.reader.search(" ", principal="alice")
        with self.assertRaises(ValueError):
            self.reader.search("needle", principal="")
        with self.assertRaises(ValueError):
            self.reader.search("needle", principal="alice", limit=0)
        self.assertEqual(self.backend.reads, [])
        self.assertFalse(hasattr(self.backend, "search_body"))


if __name__ == "__main__":
    unittest.main()
