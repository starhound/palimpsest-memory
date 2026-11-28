import tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity
class ConflictMaintenanceTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); self.s=Store(Path(self.tmp.name)/"m.sqlite3"); self.svc=Service(self.s,require_principal=True); self.p=Identity("a","d","global")
 def test_conflict_explanation_abstains_without_winner(self):
  a=self.s.remember("relay port is 22022", "test"); b=self.s.remember("relay port is 22023", "test")
  with self.s._connection(write=True) as db: db.execute("update memories set conflict_status='unresolved' where id in (?,?)",(a["id"],b["id"]))
  r=self.svc.dispatch("conflict_explain", {"left":a["id"],"right":b["id"]}, principal=self.p); self.assertEqual(r["decision"],"abstain"); self.assertEqual(r["status"],"unresolved"); self.assertNotIn("source",r["left"])
 def test_maintenance_is_report_only(self):
  r=self.svc.dispatch("maintenance_report",{},principal=self.p); self.assertEqual(r["contract_version"],"maintenance-v1"); self.assertFalse(r["automatic_mutation"])
if __name__ == "__main__": unittest.main()
