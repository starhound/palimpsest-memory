import base64, hashlib, json, os, sqlite3, tempfile, threading, unittest
from contextlib import closing
from pathlib import Path
from palimpsest.store import Store
from tests.retention_fixtures import assert_correction_bound, remember_verified

class ExtendedStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ext.sqlite3"

    def _doc(self, text):
        b = text.encode("utf-8")
        return base64.b64encode(b).decode(), hashlib.sha256(b).hexdigest()

    def _verify_active(self, s):
        # doc_sync entries are synthetic positive rows with legacy provenance;
        # admit them through the real user-confirmed repair path, never by
        # weakening retrieval eligibility.
        for fact in s.list_facts():
            result = s.provenance_repair(fact["id"], user_confirmed=True)
            self.assertEqual(result["classification"], "verified")

    def test_correct_supersedes_and_history(self):
        s = Store(self.path)
        old = remember_verified(s, "The relay lives on DigitalOcean", "user")
        new = s.correct(old["id"], "The relay lives on a new provider", "user")
        # The successor is eligible because Store.correct bound it to its own
        # correction event and new-content hash; no fixture repair.
        assert_correction_bound(s, new)
        self.assertNotEqual(old["id"], new["id"])
        self.assertEqual(new["parent_id"], old["id"])
        hits = s.search("relay")
        self.assertEqual([h["id"] for h in hits], [new["id"]])
        insp = s.inspect(new["id"])
        self.assertEqual([h["content"] for h in insp["history"]],
                         ["The relay lives on DigitalOcean", "The relay lives on a new provider"])
        # superseded row records its successor
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("SELECT superseded_by FROM memories WHERE id=?", (old["id"],)).fetchone()[0], new["id"])

    def test_forget_tombstone(self):
        s = Store(self.path)
        e = s.remember("temporary note", "user")
        out = s.forget(e["id"])
        self.assertEqual(out["status"], "deleted")
        self.assertEqual(s.search("temporary note"), [])

    def test_scope_global_visible_but_not_mutable(self):
        g = Store(self.path, workspace="global")
        ge = remember_verified(g, "global preference fact", "user")
        w = Store(self.path, workspace="project-x")
        # global fact visible in workspace search
        self.assertIn(ge["id"], [h["id"] for h in w.search("global preference")])
        # workspace cannot mutate global fact
        with self.assertRaises(ValueError):
            w.correct(ge["id"], "hijack", "user")
        with self.assertRaises(ValueError):
            w.forget(ge["id"])
        # cross-workspace isolation
        other = Store(self.path, workspace="project-y")
        with self.assertRaises(ValueError):
            other.inspect(w.remember("x-only", "user")["id"])

    def test_operational_excluded_from_prefetch(self):
        s = Store(self.path)
        remember_verified(s, "arr baseline count 42", "watchdog", category="operational")
        normal = remember_verified(s, "user likes tea", "user")
        self.assertEqual([h["id"] for h in s.search("arr baseline", prefetch=True)], [])
        self.assertEqual(len(s.search("arr baseline", prefetch=False)), 1)

    def test_doc_sync_full_contract(self):
        s = Store(self.path)
        content = "First fact about relays.\n\n§\n\nSecond fact about tunnels."
        b64, sha = self._doc(content)
        r1 = s.doc_sync("MEMORY.md", b64, sha, 0)
        self.assertEqual((r1["revision"], r1["entry_count"]), (1, 2))
        self._verify_active(s)
        self.assertEqual([h["content"] for h in s.search("tunnels")], ["Second fact about tunnels."])
        # idempotent unchanged sync
        r2 = s.doc_sync("MEMORY.md", b64, sha, 999)
        self.assertEqual(r2["revision"], 1)
        # CAS conflict on changed content with stale revision
        c2 = "Updated fact one.\n\n§\n\nSecond fact about tunnels."
        b64b, shab = self._doc(c2)
        with self.assertRaises(ValueError):
            s.doc_sync("MEMORY.md", b64b, shab, 0)
        # proper CAS update retires old entries
        r3 = s.doc_sync("MEMORY.md", b64b, shab, 1)
        self.assertEqual((r3["revision"], r3["entry_count"]), (2, 2))
        self._verify_active(s)
        self.assertEqual(s.search("relays"), [])
        self.assertEqual([h["content"] for h in s.search("Updated")], ["Updated fact one."])
        # document() roundtrip
        doc = s.document("MEMORY.md")
        self.assertEqual(doc["sha256"], shab)
        self.assertEqual(s.document("USER.md"), None)
        # invalid names / bad sha rejected
        with self.assertRaises(ValueError):
            s.doc_sync("SECRETS.md", b64, sha, 0)
        with self.assertRaises(ValueError):
            s.doc_sync("MEMORY.md", b64, "0"*64, 0)

    def test_doc_categories(self):
        s = Store(self.path)
        b64, sha = self._doc("likes concise reports")
        s.doc_sync("USER.md", b64, sha, 0)
        self._verify_active(s)
        hit = s.search("concise")[0]
        self.assertEqual(hit["category"], "user_pref")
        self.assertEqual(hit["source"], "USER.md")

    def test_concurrent_writers(self):
        s = Store(self.path)
        errors = []
        def w(i):
            try:
                for j in range(20):
                    s.remember(f"fact {i}-{j}", "thread")
            except Exception as e:
                errors.append(e)
        ts = [threading.Thread(target=w, args=(i,)) for i in range(4)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(errors, [])
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM memories WHERE status='active'").fetchone()[0], 80)

if __name__ == "__main__":
    unittest.main()
