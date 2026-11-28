import tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from tests.retention_fixtures import remember_verified

class P1MemorySemanticsTests(unittest.TestCase):
 def setUp(self):
  self.t=tempfile.TemporaryDirectory(); self.addCleanup(self.t.cleanup)
  self.s=Service(Store(Path(self.t.name)/"m.db",namespace="n",workspace="w"))
 def test_temporal_intervals_and_overdue_tasks(self):
  now="2026-09-25T12:00:00Z"
  x=self.s.dispatch("temporal_normalize",{"value":"tomorrow","now":now})
  self.assertEqual((x["start"],x["end"]),("2026-09-26T00:00:00Z","2026-09-27T00:00:00Z"))
  self.assertFalse(self.s.dispatch("temporal_normalize",{"value":"next quarter","now":now})["resolved"])
  task=self.s.dispatch("prospective_add",{"content":"call","due":"2026-09-24","request_id":"task-1"})
  self.assertEqual(self.s.dispatch("prospective_add",{"content":"call","due":"2026-09-24","request_id":"task-1"})["id"],task["id"])
  self.assertTrue(self.s.dispatch("prospective_list",{"overdue":True,"as_of":now})["results"])
  self.s.dispatch("prospective_update",{"id":task["id"],"status":"completed","request_id":"done-1"})
  with self.assertRaises(ValueError): self.s.dispatch("prospective_update",{"id":task["id"],"status":"open","request_id":"done-2"})
 def test_evidence_chain_links_and_scope_dedup(self):
  m=self.s.store.remember("relay fact","test")
  a=self.s.dispatch("evidence_append",{"content":"quote","source":"note","memory_ids":[m["id"]],"provenance":{"session_id":"s"},"request_id":"ev-1"})
  b=self.s.dispatch("evidence_append",{"content":"quote","source":"note","memory_ids":[m["id"]],"provenance":{"session_id":"s"},"request_id":"ev-1"})
  self.assertEqual(a["id"],b["id"])
  self.assertEqual(self.s.dispatch("evidence_verify",{})["valid"],True)
  self.assertEqual(self.s.dispatch("evidence_list",{})["results"][0]["memory_links"][0]["memory_id"],m["id"])
 def test_attribution_feedback_separates_signals_and_packet_is_structured(self):
  remember_verified(self.s.store, "relay is active", "note")
  result=self.s.dispatch("retrieval_attribution",{"query":"relay","event":"cited"})
  aid=result["attributions"][0]["attribution"]["id"]
  fb=self.s.dispatch("attribution_feedback",{"attribution_id":aid,"usefulness":0.2,"factuality":0.9,"request_id":"fb-1"})
  self.assertEqual((fb["usefulness"],fb["factuality"]),(0.2,0.9))
  packet=self.s.dispatch("context_packet",{"query":"relay","budget":20000})
  for key in ("primary_evidence","supporting_evidence","contradictory_evidence","unknowns","citations","confidence","scope","retrieval_explanation"):
   self.assertIn(key,packet)

 def test_context_packet_explanation_reports_delivered_count_separately(self):
  remember_verified(self.s.store, "relay fact one", "note")
  remember_verified(self.s.store, "relay fact two", "note")
  packet=self.s.dispatch("context_packet",{"query":"relay","budget":20000})
  self.assertEqual(len(packet["items"]),2)
  self.assertEqual(packet["retrieval_explanation"]["delivered"],len(packet["items"]))
  self.assertGreaterEqual(packet["retrieval_explanation"]["considered"],packet["retrieval_explanation"]["delivered"])

 def test_context_packet_abstains_when_budget_excludes_all_candidates(self):
  remember_verified(self.s.store, "relay evidence that exceeds the tiny budget " * 100, "note")
  # Fit the required JSON envelope, but not the evidence and framing copies.
  packet=self.s.dispatch("context_packet",{"query":"relay","budget":2000})
  self.assertEqual(packet["retrieval_explanation"]["considered"],1)
  self.assertLessEqual(packet["serialized_bytes"],2000)
  self.assertEqual(packet["items"],[])
  self.assertEqual(packet["confidence"],0)
  self.assertTrue(packet["abstained"])

if __name__ == "__main__": unittest.main()
