import base64
import hashlib
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from tests.retention_fixtures import remember_verified
try:
    from palimpsest.store import Store
except ModuleNotFoundError:
    Store = None

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(Store, "transactional Store is not implemented")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "test.sqlite3"
        self.store = Store(self.path)

    def test_remember_search_inspect_health(self):
        entry = remember_verified(self.store, "I prefer jasminetea", "user message")
        uuid.UUID(entry["id"])
        self.assertEqual(entry["namespace"], "cloud-hermes/default")
        self.assertEqual(entry["workspace"], "global")
        found = self.store.search("jasminetea")
        self.assertEqual([x["id"] for x in found], [entry["id"]])
        self.assertEqual(found[0]["status"], "active")
        self.assertGreater(found[0]["score"], 0)
        self.assertEqual(self.store.search("unrelatedzz"), [])
        self.assertEqual(self.store.search('" ; OR NOT *'), [])
        self.assertEqual(self.store.inspect(entry["id"])["content"], entry["content"])
        self.assertTrue(self.store.inspect(entry["id"])["history"])
        self.assertEqual(self.store.health()["status"], "ok")
        with closing(sqlite3.connect(self.path)) as db, db:
            # Startup must not change journaling before schema admission.
            # WAL and DELETE replay/concurrency are covered in schema startup tests.
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    def test_validation(self):
        for field in ("content", "source", "category", "request_id"):
            for value in ("", "  ", 7, [], False):
                kwargs = {"content": "valid", "source": "user", field: value}
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    self.store.remember(**kwargs)
        for query in (None, 3, []):
            with self.assertRaises(ValueError):
                self.store.search(query)
        for limit in (0, -1, True, 2.5, 1001):
            with self.assertRaises(ValueError):
                self.store.search("valid", limit=limit)
        with self.assertRaises(ValueError):
            self.store.search("valid", prefetch="yes")
        for scope in ({"namespace": ""}, {"workspace": None}):
            with self.assertRaises(ValueError):
                Store(self.path, **scope)
        with self.assertRaises(AttributeError):
            self.store.workspace = "evil"
        with self.assertRaises(TypeError):
            self.store.remember("valid", "user", workspace="evil")

    def test_idempotency_request_id(self):
        # 1. remember with request_id should succeed
        req_id = "req-123"
        r1 = self.store.remember("hello", "user", request_id=req_id)
        # 2. repeating identical request should return same output (idempotently)
        r2 = self.store.remember("hello", "user", request_id=req_id)
        self.assertEqual(r1["id"], r2["id"])
        # 3. different payload with same request_id should raise ValueError
        with self.assertRaises(ValueError):
            self.store.remember("different", "user", request_id=req_id)
        with self.assertRaises(ValueError):
            self.store.remember("hello", "different", request_id=req_id)
        # 4. request_id also works on correct and forget? Wait, yes, correct(id, content, source, request_id=None)

if __name__ == "__main__":
    unittest.main()
