import tempfile
import unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity
from contracts.operations import IdempotencyConflict

class IngestTurnTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.store=Store(Path(self.tmp.name)/"db.sqlite3", namespace="n", workspace="w")
        self.svc=Service(self.store, require_principal=True); self.p=Identity("agent","deploy","w")
    def tearDown(self): self.tmp.cleanup()
    def ingest(self, **kw):
        args={"conversation_id":"c1","session_id":"s1","turn_id":"t1","content":"ordinary prose"}; args.update(kw)
        return self.svc.dispatch("ingest_turn", args, principal=self.p)
    def approve_verified(self, candidate_id):
        # Approval of a receipt-bound capture is itself provenance-bound; the
        # retrieval/correction gates admit it without a separate provenance_repair.
        approved=self.svc.dispatch("candidate_approve", {"id":candidate_id}, principal=self.p)
        classification=self.svc.dispatch("provenance_inspect", {"id":approved["memory_id"]}, principal=self.p)
        self.assertEqual(classification["classification"],"verified"); self.assertTrue(classification["eligible"])
        return approved
    def test_ordinary_turn_is_source_only_and_explicit_turn_candidate(self):
        plain=self.ingest(content="I like tea.")
        self.assertEqual(plain["status"],"ignored"); self.assertIsNone(plain["candidate_id"])
        row=self.ingest(turn_id="t2",content="Please remember that I prefer tea.")
        self.assertEqual(row["status"],"candidate"); self.assertEqual(row["candidate"]["claim_type"],"preference")
        self.assertEqual(len(self.store.list_facts()),0)
    def test_idempotency_conflict_and_secret_redaction(self):
        first=self.ingest(content="remember that my favorite color is blue",request_id="r1")
        again=self.ingest(content="remember that my favorite color is blue",request_id="r1")
        self.assertEqual(first["source_turn_id"],again["source_turn_id"])
        with self.assertRaises(IdempotencyConflict): self.ingest(content="remember that my favorite color is red",request_id="r1")
        secret=self.ingest(turn_id="t3",content="remember that password=supersecret")
        self.assertEqual(secret["status"],"rejected_secret"); self.assertIsNone(secret["candidate_id"])
        source=self.store.source_turn_inspect(secret["source_turn_id"]); self.assertNotIn("supersecret",source["redacted_content"])
    def test_authenticated_approval_scope_cross_session_and_rejection(self):
        row=self.ingest(content="remember that my timezone is UTC")
        approved=self.approve_verified(row["candidate_id"])
        self.assertEqual(approved["status"],"approved"); self.assertEqual(approved["visibility"],"workspace")
        recalled=self.svc.dispatch("search", {"query":"timezone UTC"}, principal=self.p)["results"]
        self.assertEqual(recalled[0]["content"],"my timezone is UTC")
        reject=self.ingest(turn_id="t4",content="remember that I dislike olives")
        self.svc.dispatch("candidate_reject", {"id":reject["candidate_id"]}, principal=self.p)
        self.assertEqual(len(self.svc.dispatch("search", {"query":"dislike olives"}, principal=self.p)["results"]),0)
    def test_correction_links_source_and_forget_tombstones(self):
        row=self.ingest(content="remember that my editor is vim")
        approved=self.approve_verified(row["candidate_id"])
        corrected=self.svc.dispatch("correct", {"id":approved["memory_id"],"content":"my editor is emacs","source":"correction","request_id":"corr"}, principal=self.p)
        self.assertEqual(corrected["parent_id"],approved["memory_id"])
        self.svc.dispatch("forget", {"id":corrected["id"]}, principal=self.p)
        self.assertEqual(self.svc.dispatch("search", {"query":"editor emacs"}, principal=self.p)["results"],[])
        with self.store._connection() as db: self.assertEqual(db.execute("select count(*) from promotion_events").fetchone()[0],1)

if __name__=="__main__": unittest.main()
