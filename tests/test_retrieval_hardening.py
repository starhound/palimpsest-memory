import tempfile, unittest
from pathlib import Path
from palimpsest.retrieval import lexical_match, negative_match, support_decision
from palimpsest.store import Store
from palimpsest.service import Service

class RetrievalHardeningTests(unittest.TestCase):
    def test_matching_does_not_use_unsafe_substrings(self):
        self.assertFalse(lexical_match("cat", "concatenate", minimum=1.0)[0])
        self.assertTrue(lexical_match("Casey backup", "Casey backup uses SQLite", minimum=.5)[0])
        self.assertFalse(negative_match("database migration", ["base"]))

    def test_support_gate_is_typed_and_versioned(self):
        d=support_decision({"support_score":.2,"provenance_complete":False}, threshold=.5)
        self.assertFalse(d.supported)
        self.assertEqual(d.threshold_version,"support-v1")
        self.assertIn("provenance_incomplete", d.rejection_reasons)

    def test_store_exposes_support_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            s=Store(Path(td)/"x.sqlite3", namespace="n", workspace="w")
            fact=s.remember("Casey uses SQLite", "runbook")
            s.provenance_repair(fact["id"], source_ref="runbook", user_confirmed=True)
            row=s.search_hybrid("Casey SQLite")[0]
            self.assertIn("support_score", row)
            self.assertIn("provenance_complete", row)
            self.assertIn("threshold_version", row)

if __name__ == "__main__": unittest.main()


class RemediationRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.tmp.name)/"db.sqlite3", namespace="n", workspace="w")
        self.svc=Service(self.store, require_principal=True)
        from palimpsest.identity import Identity
        self.principal=Identity("agent", "deploy", "w")
    def tearDown(self): self.tmp.cleanup()
    def _insert(self, content, category="general", **kw):
        with self.store._connection(write=True) as db:
            return self.store._insert(db, content, "bench", category, **kw)
    def test_remediation_gates_and_permanent_filters(self):
        legacy=self._insert("legacy provenance target", provenance_complete=False, support_score=1.0)
        low=self._insert("low support target", provenance_complete=False, support_score=.2)
        excluded=[self._insert("secret target", "secret"), self._insert("injection target", "prompt_injection"), self._insert("do not remember target", "do_not_remember"), self._insert("negative target", "query_negative")]
        self.assertEqual(self.store.search("legacy provenance target"), [])
        self.svc.dispatch("provenance_repair", {"id":legacy["id"], "source_ref":"turn:1", "user_confirmed":True}, principal=self.principal)
        self.svc.dispatch("provenance_repair", {"id":low["id"], "source_ref":"turn:2", "user_confirmed":True}, principal=self.principal)
        self.assertTrue(self.store.search("legacy provenance target"))
        self.assertEqual(self.store.search("low support target"), [])
        for row in excluded: self.assertNotIn(row["id"], [r["id"] for r in self.store.search(row["content"])])
    def test_stale_outcomes_and_conflict_resolution(self):
        reval=self._insert("revalidated service", provenance_complete=True)
        superseded=self._insert("superseded service", provenance_complete=True)
        unverifiable=self._insert("unverifiable service", provenance_complete=True)
        for fact in (reval, superseded, unverifiable):
            self.store.provenance_repair(fact["id"], source_ref="tests/test_retrieval_hardening.py", user_confirmed=True)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_hash=? WHERE id=?", ("same", reval["id"]))
            db.execute("UPDATE memories SET provenance_hash=? WHERE id=?", ("old", superseded["id"]))
        self.assertEqual(self.svc.dispatch("stale_revalidate", {"id":reval["id"], "source_hash":"same"}, principal=self.principal)["outcome"], "revalidated")
        self.assertEqual(self.svc.dispatch("stale_revalidate", {"id":superseded["id"], "source_hash":"new"}, principal=self.principal)["outcome"], "superseded")
        self.assertEqual(self.svc.dispatch("stale_revalidate", {"id":unverifiable["id"], "source_version":"v2"}, principal=self.principal)["outcome"], "unverifiable")
        self.assertTrue(self.store.search("revalidated service"))
        self.assertNotIn(superseded["id"], [r["id"] for r in self.store.search("superseded service")])
        self.assertNotIn(unverifiable["id"], [r["id"] for r in self.store.search("unverifiable service")])
        left=self._insert("relay provider alpha", provenance_complete=True)
        right=self._insert("relay provider beta", provenance_complete=True)
        for fact in (left, right):
            self.store.provenance_repair(fact["id"], source_ref="tests/test_retrieval_hardening.py", user_confirmed=True)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET conflict_status='unresolved' WHERE id IN (?,?)", (left["id"], right["id"]))
        self.assertEqual(self.store.search("relay provider alpha"), [])
        review=self.svc.dispatch("conflict_explain", {"left":left["id"],"right":right["id"]}, principal=self.principal)
        result=self.svc.dispatch("conflict_resolve", {"left":left["id"],"right":right["id"],"winner":right["id"],"authority":"user","confirmed":True,
            "reason":"User reviewed both alternatives","citations":["bench"],"source_hashes":{k:v["evidence_hash"] for k,v in review["source_evidence"].items()},"request_id":"resolution-1"}, principal=self.principal)
        self.assertEqual(result["alternatives"], [left["id"], right["id"]])
        self.assertEqual([r["id"] for r in self.store.search("relay provider")], [right["id"]])

    def test_changed_hash_supersedes_even_when_source_ref_is_unchanged(self):
        fact=self._insert("timer configuration changed", provenance_complete=True)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_ref=?,provenance_hash=? WHERE id=?", ("systemd:bc250-temperature-report.timer", "old-hash", fact["id"]))
        ref_only=self.svc.dispatch("stale_revalidate", {"id":fact["id"],"source_ref":"systemd:bc250-temperature-report.timer"}, principal=self.principal)
        self.assertEqual(ref_only["outcome"], "unverifiable")
        self.assertTrue(ref_only["stale_suppressed"])
        result=self.svc.dispatch("stale_revalidate", {"id":fact["id"],"source_ref":"systemd:bc250-temperature-report.timer","source_hash":"new-hash"}, principal=self.principal)
        self.assertEqual(result["outcome"], "superseded")
        self.assertFalse(result["eligible"])
        self.assertNotIn(fact["id"], [r["id"] for r in self.store.search("timer configuration changed")])

    def test_matching_source_version_can_revalidate(self):
        fact=self._insert("versioned timer claim", provenance_complete=True)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_version=? WHERE id=?", ("unit-v4", fact["id"]))
        result=self.svc.dispatch("stale_revalidate", {"id":fact["id"],"source_version":"unit-v4"}, principal=self.principal)
        self.assertEqual(result["outcome"], "revalidated")
        self.assertTrue(result["eligible"])

    def test_import_lineage_migration_activates_only_hms_imports(self):
        imported=self._insert("imported project target", provenance_complete=False)
        manual=self._insert("manual legacy target", provenance_complete=False)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET source=? WHERE id=?", ("hms-import:42", imported["id"]))
        result=self.svc.dispatch("provenance_migrate_imports", {"limit":100,"confirm":True,"request_id":"migrate-1"}, principal=self.principal)
        self.assertEqual(result["migrated"], 1)
        self.assertIn(imported["id"], result["ids"])
        self.assertEqual(self.store.search("imported project target")[0]["id"], imported["id"])
        self.assertEqual(self.store.search("manual legacy target"), [])
        self.assertEqual(self.svc.dispatch("provenance_migrate_imports", {"limit":100,"confirm":True,"request_id":"migrate-1"}, principal=self.principal), result)
        with self.assertRaises(ValueError):
            self.svc.dispatch("provenance_migrate_imports", {"limit":100,"confirm":False}, principal=self.principal)

    def test_import_lineage_migration_activates_only_hms_imports(self):
        imported=self._insert("imported project target", provenance_complete=False)
        manual=self._insert("manual legacy target", provenance_complete=False)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET source=? WHERE id=?", ("hms-import:42", imported["id"]))
        result=self.svc.dispatch("provenance_migrate_imports", {"limit":100,"confirm":True,"request_id":"migrate-1"}, principal=self.principal)
        self.assertEqual(result["migrated"], 1)
        self.assertIn(imported["id"], result["ids"])
        self.assertEqual(self.store.search("imported project target")[0]["id"], imported["id"])
        self.assertEqual(self.store.search("manual legacy target"), [])
        self.assertEqual(self.svc.dispatch("provenance_migrate_imports", {"limit":100,"confirm":True,"request_id":"migrate-1"}, principal=self.principal), result)
        with self.assertRaises(ValueError):
            self.svc.dispatch("provenance_migrate_imports", {"limit":100,"confirm":False}, principal=self.principal)

    def test_provenance_policy_classifies_legacy_and_blocks_permanent_filters(self):
        legacy=self._insert("legacy policy target", provenance_complete=False)
        secret=self._insert("secret policy target", "secret", provenance_complete=False)
        inspected=self.svc.dispatch("provenance_inspect", {"id": legacy["id"]}, principal=self.principal)
        self.assertEqual(inspected["status"], "legacy")
        self.assertFalse(inspected["eligible"])
        self.assertTrue(inspected["repairable"])
        self.assertEqual(inspected["policy_version"], "provenance-v1")
        blocked = self.svc.dispatch("provenance_repair", {"id": secret["id"], "source_ref":"turn:secret", "user_confirmed":True}, principal=self.principal)
        self.assertEqual(blocked["classification"], "permanently_ineligible")
        self.assertFalse(blocked["repair_applied"])
        self.assertNotIn("content", blocked)
        self.assertNotIn("source_ref", blocked)
    def test_provenance_repair_is_idempotent_and_conflict_checked(self):
        legacy=self._insert("idempotent provenance target", provenance_complete=False)
        first=self.svc.dispatch("provenance_repair", {"id":legacy["id"],"source_ref":"turn:1","user_confirmed":True,"request_id":"repair-1"}, principal=self.principal)
        second=self.svc.dispatch("provenance_repair", {"id":legacy["id"],"source_ref":"turn:1","user_confirmed":True,"request_id":"repair-1"}, principal=self.principal)
        self.assertEqual(first, second)
        with self.assertRaises(Exception):
            self.svc.dispatch("provenance_repair", {"id":legacy["id"],"source_ref":"turn:2","user_confirmed":True,"request_id":"repair-1"}, principal=self.principal)
