import tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity
from tests.retention_fixtures import remember_verified

class UnifiedUsefulnessTests(unittest.TestCase):
    def test_usefulness_links_learning_and_rehearsal_once(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        store=Store(Path(tmp.name)/"memory.sqlite3")
        service=Service(store, require_principal=True)
        principal=Identity("agent", "deploy", "global")
        remember_verified(store, "relay endpoint is available", "test")
        attributed=service.dispatch("retrieval_attribution", {"query":"relay endpoint"}, principal=principal)
        self.assertTrue(attributed["attributions"])
        attribution_id=attributed["attributions"][0]["attribution"]["id"]
        first=service.dispatch("usefulness_feedback", {"attribution_id": attribution_id, "usefulness": 1.0, "factuality": 0.9, "request_id":"feedback-1"}, principal=principal)
        second=service.dispatch("usefulness_feedback", {"attribution_id": attribution_id, "usefulness": 1.0, "factuality": 0.9, "request_id":"feedback-1"}, principal=principal)
        self.assertEqual(first, second)
        learning=service.dispatch("learning_summary", {"limit": 10}, principal=principal)
        self.assertEqual(learning["count"], 1)
        audit=store.belief_audit(attributed["attributions"][0]["id"])
        self.assertEqual(audit["rehearsal"]["count"], 1)

if __name__ == "__main__": unittest.main()
