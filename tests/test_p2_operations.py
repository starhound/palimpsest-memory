import tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity
from tests.retention_fixtures import remember_verified

class P2OperationsTests(unittest.TestCase):
    def test_schema_identity_audit_and_relay_status_are_scoped(self):
        with tempfile.TemporaryDirectory() as d:
            s=Store(Path(d)/"x.sqlite3", namespace="n", workspace="w")
            svc=Service(s, require_principal=True); p=Identity("agent-a","dep-a","w")
            row=svc.dispatch("remember", {"content":"lifecycle marker","source":"test","request_id":"r-1"}, principal=p)
            events=svc.dispatch("audit_list", {"limit":20}, principal=p)
            self.assertTrue(any(e["operation"]=="remember" and e["request_id"]=="r-1" for e in events["results"]))
            self.assertEqual(svc.dispatch("health", {}, principal=p)["schema_version"], "2"); self.assertIn("commit", svc.dispatch("health", {}, principal=p))
            self.assertEqual(svc.dispatch("relay_status", {}, principal=p)["mode"], "offline")
            self.assertNotIn("lifecycle marker", str(events))

    def test_backup_metadata_and_restore_failure_are_non_destructive(self):
        with tempfile.TemporaryDirectory() as d:
            src=Path(d)/"src.sqlite3"; dst=Path(d)/"backup.sqlite3"
            s=Store(src); remember_verified(s, "backup marker","test")
            svc=Service(s)
            for operation, field in (("backup", "source"), ("restore", "backup")):
                with self.assertRaisesRegex(ValueError, "palimpsest.recovery_drill"):
                    svc.dispatch(operation, {field:str(src),"destination":str(dst)})
            self.assertFalse(dst.exists())
            self.assertEqual(svc.dispatch("health", {})["backups"]["verified"], 0)
            self.assertEqual(s.search("backup marker")[0]["content"], "backup marker")

    def test_concurrent_same_request_id_is_idempotent(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"x.sqlite3"; Store(path)
            out=[]; worker_errors=[]
            def run():
                # Worker failures must surface: this test previously passed
                # while concurrent Store startups died with SQLITE_BUSY.
                try:
                    out.append(Store(path).remember("once","test",request_id="same"))
                except BaseException as exc:
                    worker_errors.append(exc)
            ts=[threading.Thread(target=run) for _ in range(8)]
            [t.start() for t in ts]; [t.join() for t in ts]
            self.assertEqual(worker_errors, [])
            self.assertEqual(len(out), 8)
            self.assertEqual(len({x["id"] for x in out}), 1)
            self.assertEqual(len(Store(path).list_facts()), 1)

if __name__ == "__main__": unittest.main()
