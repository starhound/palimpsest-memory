import tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity
from tests.retention_fixtures import remember_verified

class RehearsalAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.s=Store(Path(self.tmp.name)/'m.sqlite3')
        self.svc=Service(self.s, require_principal=True)
        self.principal=Identity("agent", "deploy", "global")
    def test_explicit_rehearsal_is_bounded_and_visible(self):
        f=remember_verified(self.s,'Casey relay is private','test')
        for _ in range(20): self.s.rehearse(f['id'],'test')
        result=self.s.search_hybrid('Casey relay',limit=1)[0]
        self.assertEqual(result['rehearsal_score'],1.0)
        self.assertEqual(self.s.belief_audit(f['id'])['rehearsal']['count'],20)
    def test_audit_preserves_history_and_citations(self):
        f=remember_verified(self.s,'The relay port is 22022','test')
        newer=self.s.correct(f['id'],'The relay port is 22023','test')
        audit=self.s.belief_audit(newer['id'])
        self.assertEqual(audit['history'][0]['id'],f['id'])
        self.assertEqual(audit['fact']['id'],newer['id'])
        self.assertIn('temporal',audit); self.assertIn('trust_evidence',audit)
    def test_rehearsal_is_idempotent_and_keeps_event_history(self):
        f=self.s.remember("rehearsal lifecycle fact", "test")
        first=self.svc.dispatch("rehearse", {"fact_id":f["id"],"source":"explicit","request_id":"reh-1"}, principal=self.principal)
        second=self.svc.dispatch("rehearse", {"fact_id":f["id"],"source":"explicit","request_id":"reh-1"}, principal=self.principal)
        self.assertEqual(first, second)
        with self.s._connection() as db:
            self.assertEqual(db.execute("select count(*) from fact_rehearsal_events where fact_id=?", (f["id"],)).fetchone()[0], 1)
        audit=self.s.belief_audit(f["id"])
        self.assertEqual(audit["rehearsal"]["count"], 1)
        self.assertEqual(len(audit["rehearsal_events"]), 1)
    def test_store_rehearse_rejects_request_id_reused_for_different_fact(self):
        a=self.s.remember("rehearsal conflict fact alpha", "test")
        b=self.s.remember("rehearsal conflict fact beta", "test")
        self.s.rehearse(a["id"], "explicit", request_id="reh-conflict")
        with self.assertRaisesRegex(ValueError, "idempotency key conflict"):
            self.s.rehearse(b["id"], "explicit", request_id="reh-conflict")
        self.assertEqual(self.s.belief_audit(b["id"])["rehearsal"]["count"], 0)
        self.assertEqual(self.s.belief_audit(a["id"])["rehearsal"]["count"], 1)

if __name__ == '__main__': unittest.main()
