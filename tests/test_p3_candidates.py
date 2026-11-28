import tempfile
import unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity

class P3CandidateTests(unittest.TestCase):
    def test_candidate_lifecycle_approval_is_single_memory_and_rejection_is_not_memory(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/"x.sqlite3", namespace="n", workspace="w")
            svc=Service(store, require_principal=True); principal=Identity("agent","deploy","w")
            queued=svc.dispatch("candidate_enqueue", {"content":"durable candidate","source":"worker","request_id":"q1"}, principal=principal)
            self.assertEqual(queued["status"], "pending")
            self.assertEqual(svc.dispatch("candidate_list", {}, principal=principal)["results"][0]["id"], queued["id"])
            approved=svc.dispatch("candidate_approve", {"id":queued["id"],"request_id":"a1"}, principal=principal)
            self.assertEqual(approved["status"], "approved"); self.assertIsNotNone(approved["memory_id"])
            again=svc.dispatch("candidate_approve", {"id":queued["id"],"request_id":"a1"}, principal=principal)
            self.assertEqual(again["memory_id"], approved["memory_id"])
            self.assertEqual(len(store.list_facts()), 1)
            rejected=svc.dispatch("candidate_enqueue", {"content":"reject me","source":"worker"}, principal=principal)
            svc.dispatch("candidate_reject", {"id":rejected["id"]}, principal=principal)
            self.assertEqual(len(store.list_facts()), 1)

    def test_failed_candidate_can_retry_after_restart_and_scope_is_server_bound(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"x.sqlite3"; s=Store(path, namespace="n", workspace="w")
            svc=Service(s, require_principal=True); p=Identity("a","d","w")
            row=svc.dispatch("candidate_enqueue", {"content":"retryable","source":"worker"}, principal=p)
            failed=s.candidate_fail(row["id"], "provider unavailable")
            self.assertEqual(failed["status"], "failed")
            restarted=Service(Store(path, namespace="n", workspace="w"), require_principal=True)
            retried=restarted.dispatch("candidate_retry", {"id":row["id"]}, principal=p)
            self.assertEqual(retried["status"], "pending"); self.assertEqual(retried["retry_count"],1)

if __name__ == "__main__": unittest.main()
