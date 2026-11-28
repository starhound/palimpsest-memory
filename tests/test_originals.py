import tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.originals import localize_conflict, role_parse
from tests.retention_fixtures import remember_verified

class TestConflictLocalization(unittest.TestCase):
    def test_value_conflict_localized(self):
        r = localize_conflict("SSH tunnel port is 22222", "SSH tunnel port is 22333")
        self.assertEqual([d["role"] for d in r["disagreeing_roles"]], ["value"])
        self.assertEqual([a["role"] for a in r["agreeing_roles"]], ["subject"])
        self.assertIn("conflict on: value", r["verdict"])

    def test_location_conflict_localized(self):
        r = localize_conflict("ARR creds live in /home/example/.config/runtime.yaml",
                              "ARR creds live in /etc/arr/creds.yaml")
        self.assertIn("location", [d["role"] for d in r["disagreeing_roles"]])
        self.assertIn("subject", [a["role"] for a in r["agreeing_roles"]])

    def test_identical_facts(self):
        r = localize_conflict("user prefers concise reports", "user prefers concise reports")
        self.assertEqual(r["verdict"], "no structural difference")
        self.assertEqual(r["overall_similarity"], 1.0)

    def test_unilateral(self):
        r = localize_conflict("sample at 192.0.2.52", "sample at 192.0.2.52 routes via relay")
        self.assertTrue(r["unilateral_roles"] or r["agreeing_roles"] or r["disagreeing_roles"])

    def test_determinism(self):
        a = localize_conflict("media host is node-a at 192.0.2.175", "media host is node-b at 192.0.2.176")
        b = localize_conflict("media host is node-a at 192.0.2.175", "media host is node-b at 192.0.2.176")
        self.assertEqual(a, b)

class TestTrustBackprop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = Store(Path(self.tmp.name) / "t.sqlite3")
        from palimpsest.service import Service
        from palimpsest.identity import Identity
        self.svc = Service(self.s, require_principal=True)
        self.principal = Identity("agent", "deploy", "global")

    def test_decision_citations_and_feedback(self):
        f = remember_verified(self.s, "casey jump box at 192.0.2.52", "user")
        ep = self.s.decide("deploy via casey", "success", [f["id"]])
        self.assertEqual(ep["cited_facts"], [f["id"]])
        self.s.outcome_feedback(ep["id"], positive=True, magnitude=0.2)
        self.assertEqual(self.s.fact_trust(f["id"])["trust"], 0.2)
        # bounded at +1
        for _ in range(10):
            self.s.outcome_feedback(ep["id"], positive=True, magnitude=0.5)
        self.assertLessEqual(self.s.fact_trust(f["id"])["trust"], 1.0)
        # negative feedback lowers, floor -1
        for _ in range(20):
            self.s.outcome_feedback(ep["id"], positive=False, magnitude=0.5)
        self.assertGreaterEqual(self.s.fact_trust(f["id"])["trust"], -1.0)
        # trust surfaces in search but never hides the fact
        hits = self.s.search("casey jump box")
        self.assertEqual(len(hits), 1)
        self.assertLess(hits[0]["trust"], 0.0)

    def test_feedback_preserves_trust_transition_events(self):
        f = self.s.remember("auditable trust fact", "user")
        ep = self.s.decide("use fact", "observed", [f["id"]])
        self.s.outcome_feedback(ep["id"], positive=True, magnitude=0.25)
        self.s.outcome_feedback(ep["id"], positive=False, magnitude=0.1)
        with self.s._connection() as db:
            events = [dict(r) for r in db.execute("SELECT * FROM fact_trust_events WHERE fact_id=? ORDER BY created_at,id", (f["id"],)).fetchall()]
        self.assertEqual(len(events), 2)
        events.sort(key=lambda event: event["trust_before"])
        self.assertEqual((events[0]["trust_before"], events[0]["trust_after"]), (0.0, 0.25))
        self.assertEqual((events[1]["trust_before"], events[1]["trust_after"]), (0.25, 0.15))
        self.assertEqual(events[0]["episode_id"], ep["id"])
        audit = self.s.belief_audit(f["id"])
        self.assertEqual(len(audit["trust_events"]), 2)
        self.assertEqual(audit["trust_evidence"], 2)

    def test_outcome_feedback_request_id_is_replay_safe(self):
        f = self.s.remember("replay-safe trust fact", "user")
        ep = self.s.decide("use fact", "observed", [f["id"]])
        first = self.svc.dispatch("outcome_feedback", {"episode_id": ep["id"], "positive": True, "magnitude": 0.25, "request_id": "feedback-1"}, principal=self.principal)
        second = self.svc.dispatch("outcome_feedback", {"episode_id": ep["id"], "positive": True, "magnitude": 0.25, "request_id": "feedback-1"}, principal=self.principal)
        self.assertEqual(first, second)
        self.assertEqual(self.s.fact_trust(f["id"])["trust"], 0.25)
        self.assertEqual(self.s.fact_trust(f["id"])["evidence_count"], 1)
        with self.s._connection() as db:
            self.assertEqual(db.execute("select count(*) from fact_trust_events where fact_id=?", (f["id"],)).fetchone()[0], 1)
        with self.assertRaises(Exception):
            self.svc.dispatch("outcome_feedback", {"episode_id": ep["id"], "positive": False, "magnitude": 0.25, "request_id": "feedback-1"}, principal=self.principal)

    def test_feedback_requires_citations(self):
        with self.assertRaises(ValueError):
            self.s.outcome_feedback("nonexistent", positive=True)

    def test_trust_evidence_count(self):
        f = self.s.remember("fact one", "user")
        ep = self.s.decide("d", "ok", [f["id"]])
        self.s.outcome_feedback(ep["id"], True, 0.1)
        self.s.outcome_feedback(ep["id"], False, 0.1)
        self.assertEqual(self.s.fact_trust(f["id"])["evidence_count"], 2)

class TestCanaries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "c.sqlite3"

    def test_canary_invisible_and_tripwired(self):
        s = Store(self.path)
        c = s.plant_canary()
        # invisible in own workspace search and list_facts
        self.assertEqual(s.search("canary"), [])
        remember_verified(s, "real fact about relays", "user")
        self.assertEqual(len(s.search("relays")), 1)
        self.assertTrue(all("canary" not in (f.get("content") or "") for f in s.list_facts()))
        # foreign retrieval event -> tripwire fires
        import sqlite3
        db = sqlite3.connect(self.path)
        db.execute("INSERT INTO retrieval_log(fact_id, workspace, query, at) VALUES(?, 'ws-b', 'q', '2026-09-25')", (c["id"],))
        db.commit(); db.close()
        alerts = s.canary_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["canary_ws"], "global")
        h = s.health()
        self.assertEqual(h["canary_leaks"], 1)
        self.assertEqual(h["canaries_planted"], 1)

    def test_no_leak_no_alert(self):
        s = Store(self.path)
        s.plant_canary()
        s.remember("normal fact", "user")
        s.search("normal")
        self.assertEqual(s.canary_alerts(), [])
        self.assertEqual(s.health()["canary_leaks"], 0)

if __name__ == "__main__":
    unittest.main()
