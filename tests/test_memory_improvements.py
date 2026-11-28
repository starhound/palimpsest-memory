import tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service

class ImprovementsTests(unittest.TestCase):
 def setUp(self):
  self.t=tempfile.TemporaryDirectory(); self.s=Store(Path(self.t.name)/"m.db",namespace="n",workspace="w"); self.v=Service(self.s)
 def tearDown(self): self.t.cleanup()
 def test_preference_and_session_lifecycle(self):
  p=self.v.dispatch("preference_observe",{"content":"dark mode","source":"user"})
  self.assertEqual(self.v.dispatch("preference_list",{})["results"][0]["id"],p["id"])
  self.v.dispatch("preference_expire",{"id":p["id"]})
  self.assertEqual(self.v.dispatch("preference_list",{})["results"],[])
  self.v.dispatch("session_open",{"session_id":"x"})
  self.v.dispatch("session_put",{"session_id":"x","content":"hello"})
  self.v.dispatch("session_pin",{"session_id":"x","content":"keep"})
  self.assertEqual(len(self.v.dispatch("session_get",{"session_id":"x"})["results"]),2)
  self.v.dispatch("session_unpin",{"session_id":"x","content":"keep"})
  self.v.dispatch("session_close",{"session_id":"x"})
 def test_improvements(self):
  task=self.v.dispatch("prospective_add",{"content":"follow up","due":"tomorrow"})
  self.assertEqual(self.v.dispatch("prospective_list",{})["results"][0]["id"],task["id"])
  e=self.v.dispatch("evidence_append",{"content":"source quote","source":"note"})
  self.assertTrue(e["immutable"])
  r=self.v.dispatch("intent_route",{"query":"please remember this"})
  self.assertEqual(r["intent"],"memory_write")
  a=self.v.dispatch("retrieval_attribution",{"query":"source quote"})
  self.assertIn("attributions",a)
  w=self.v.dispatch("workflow_create",{"name":"safe","steps":["inspect","report"]})
  self.assertEqual(self.v.dispatch("workflow_list",{})["results"][0]["name"],"safe")
  self.assertEqual(self.v.dispatch("temporal_normalize",{"value":"tomorrow"})["normalized"],"relative:tomorrow")
 def test_retrieval_attribution_rejects_unknown_events_without_writing(self):
  self.s.remember("bounded event fact for attribution", "test")
  with self.s._connection() as db: before=db.execute("SELECT COUNT(*) FROM attribution_events").fetchone()[0]
  with self.assertRaisesRegex(ValueError, "event"):
   self.v.dispatch("retrieval_attribution", {"query":"bounded event fact", "event":"guessed"})
  with self.s._connection() as db: after=db.execute("SELECT COUNT(*) FROM attribution_events").fetchone()[0]
  self.assertEqual(after,before)

 def test_aliases_and_generated_session_id(self):
  routed=self.v.dispatch("memory_route",{"query":"please remember this"})
  self.assertEqual(routed["intent"],"memory_write")
  evidence=self.v.dispatch("evidence_record",{"content":"alias quote","source":"note"})
  self.assertTrue(evidence["immutable"])
  opened=self.v.dispatch("session_open",{})
  self.assertTrue(opened["id"])
  self.assertEqual(opened["status"],"open")
  self.v.dispatch("session_put",{"session_id":opened["id"],"content":"hello"})
  self.assertEqual(self.v.dispatch("session_get",{"session_id":opened["id"]})["results"][0]["content"],"hello")

if __name__=="__main__": unittest.main()
