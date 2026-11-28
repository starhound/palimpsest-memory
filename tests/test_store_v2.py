import shutil, sqlite3, tempfile, unittest
from contextlib import closing
from pathlib import Path
from palimpsest.store import Store, extract_entities, freshness_resolve, same_claim
from tests.retention_fixtures import assert_correction_bound, remember_verified

class TestExtract(unittest.TestCase):
    def test_entities(self):
        e = extract_entities("Sample relay at 192.0.2.52 routes to relay.example.invalid via /opt/example/relay-client; HMB uses ARR. The user likes tea.")
        joined = " | ".join(e)
        self.assertIn("192.0.2.52", e); self.assertIn("relay.example.invalid", e)
        self.assertIn("/opt/example/relay-client", e); self.assertIn("Sample", e); self.assertIn("ARR", e)
        self.assertNotIn("The", e); self.assertNotIn("I", e)

class TestSameClaim(unittest.TestCase):
    def a(self, content, entities):
        return {"content": content, "entities": entities}
    def test_counterparts(self):
        self.assertTrue(same_claim(self.a("relay lives on DigitalOcean", ["relay","DigitalOcean"]),
                                   self.a("relay lives on Vultr now", ["relay","Vultr"])))
        # entity overlap but completely different topic -> not counterparts
        self.assertFalse(same_claim(self.a("relay lives on DigitalOcean", ["relay"]),
                                    self.a("relay was audited yesterday", ["relay"])))
        # no entities: content-based only
        self.assertTrue(same_claim(self.a("user prefers terse reports", []),
                                   self.a("user prefers terse replies", [])))

class TestFreshness(unittest.TestCase):
    def test_timestamps_do_not_confer_authority(self):
        results = [
            {"content": "tunnel port is 22222", "entities": ["tunnel"], "t_valid": "2026-09-01"},
            {"content": "tunnel port is 22999", "entities": ["tunnel"], "t_valid": "2026-09-20"},
            {"content": "plex host is 192.0.2.175", "entities": ["plex"], "t_valid": "2026-08-01"},
        ]
        out = freshness_resolve(results)
        self.assertEqual(out, results)
        self.assertTrue(all("freshness_applied" not in row for row in out))

class TestStoreV2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "v2.sqlite3"

    def test_bi_temporal_and_as_of(self):
        s = Store(self.path)
        remember_verified(s, "old fact about tea", "user", t_valid="2026-01-01")
        remember_verified(s, "new fact about tea", "user", t_valid="2026-06-01")
        # as_of between the two: only old visible
        mid = s.search("tea", as_of="2026-03-01")
        self.assertEqual([r["content"] for r in mid], ["old fact about tea"])
        # Both independently recorded claims survive; timestamp is not authority.
        now = s.search("tea")
        self.assertEqual({r["content"] for r in now}, {"old fact about tea", "new fact about tea"})
        # as_of in the past shows the world as it was: resolution off for historical queries
        mid = s.search("tea", as_of="2026-03-01")
        self.assertEqual(len(mid), 1)

    def test_correct_sets_t_invalid_and_chain(self):
        s = Store(self.path)
        old = remember_verified(s, "ARR creds live at /home/example/.config/runtime.yaml", "user")
        new = s.correct(old["id"], "ARR creds live at /vault/arr.yaml", "user")
        # The corrected revision is eligible because Store.correct bound it to
        # its correction event and the NEW content hash; no fixture repair.
        assert_correction_bound(s, new)
        self.assertEqual(new["chain_root"], old["id"])
        self.assertEqual(new["parent_id"], old["id"])
        hits = s.search("ARR creds")
        self.assertEqual([h["id"] for h in hits], [new["id"]])
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("SELECT status, t_invalid FROM memories WHERE id=?", (old["id"],)).fetchone()
            self.assertEqual(row[0], "superseded")
            self.assertIsNotNone(row[1])

    def test_entities_and_hub_spoke(self):
        s = Store(self.path)
        s.remember("casey jump box at 192.0.2.52", "user")
        s.remember("plex serves media from 192.0.2.175", "user")
        facts = s.list_facts()
        by_content = {f["content"]: f for f in facts}
        self.assertIn("192.0.2.52", by_content["casey jump box at 192.0.2.52"]["entities"])
        hub = s.entity_facts("192.0.2.52")
        self.assertEqual(len(hub), 1)
        self.assertEqual(hub[0]["content"], "casey jump box at 192.0.2.52")

    def test_episode_layer(self):
        s = Store(self.path)
        e1 = s.episode("decision", "decided to build Palimpsest", event_time="2026-09-25T10:00:00Z")
        e2 = s.episode("incident", "tunnel watchdog restarted the tunnel")
        self.assertEqual(e1["event_time"], "2026-09-25T10:00:00Z")
        eps = s.episodes(limit=10)
        self.assertEqual(len(eps), 2)
        only_inc = s.episodes(limit=10, kind="incident")
        self.assertEqual([e["kind"] for e in only_inc], ["incident"])
        h = s.health()
        self.assertEqual(h["episodes"], 2)
        self.assertTrue(h["bi_temporal"])

    def test_v01_db_refused_without_implicit_migration(self):
        # build a v0.1-style db (no t_valid/t_invalid/chain_root columns)
        db = sqlite3.connect(self.path)
        db.executescript("""
            CREATE TABLE memories (
                id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                content TEXT NOT NULL, source TEXT NOT NULL, category TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active', parent_id TEXT, superseded_by TEXT,
                document_name TEXT,
                created_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00Z');
        """)
        db.execute("INSERT INTO memories(id,namespace,workspace,content,source,category) VALUES('legacy1','cloud-hermes/default','global','legacy fact about tunnels','user','general')")
        db.commit(); db.close()
        before = self.path.read_bytes()
        # An old partial schema is not the complete baseline eligible for
        # identity-bound adoption. Do not normalize data merely by opening it.
        for options in ({}, {'read_only': True}, {'initialize': False}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'separately authorized'):
                Store(self.path, **options)
            self.assertEqual(self.path.read_bytes(), before)

    def test_search_hybrid(self):
        s = Store(self.path)
        remember_verified(s, "casey jump box at 192.0.2.52 handles relay", "user")
        remember_verified(s, "tea preferences: jasmine", "user")
        out = s.search_hybrid("casey relay")
        self.assertTrue(out)
        self.assertIn("lex_score", out[0]); self.assertIn("holo_score", out[0]); self.assertIn("entity_score", out[0])
        self.assertEqual(out[0]["content"], "casey jump box at 192.0.2.52 handles relay")

if __name__ == "__main__":
    unittest.main()
