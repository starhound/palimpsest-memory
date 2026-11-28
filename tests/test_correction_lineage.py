import sqlite3
import tempfile
import unittest
from pathlib import Path

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_correction_applicability import assert_revision_bound


class CorrectionLineageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "memory.sqlite3", namespace="n", workspace="w")
        self.service = Service(self.store)
        self.principal = Identity("reviewer", "deploy", "w")
        self.old = remember_verified(self.store, "Project timeout is 30 seconds", "user", t_valid="2026-01-01T00:00:00Z")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET created_at=? WHERE id=?", ("2026-01-01T00:00:00Z", self.old["id"]))

    def test_correction_event_preserves_evidence_actor_and_historical_revision(self):
        new = self.service.dispatch("correct", {
            "id": self.old["id"], "content": "Project timeout is 45 seconds",
            "source": "user-confirmation:turn-9", "t_valid": "2026-01-10T00:00:00Z",
            "request_id": "correction-1",
        }, principal=self.principal)
        assert_revision_bound(self.store, new, principal=self.principal)
        self.assertEqual(self.store.search("Project timeout", as_of="2026-01-05T00:00:00Z")[0]["id"], self.old["id"])
        self.assertEqual(self.store.search("Project timeout", as_of="2026-01-11T00:00:00Z")[0]["id"], new["id"])
        self.assertEqual([row["id"] for row in self.store.search("Project timeout")], [new["id"]])

        report = self.service.dispatch("correction_history", {"id": self.old["id"]}, principal=self.principal)
        self.assertEqual(len(report["events"]), 1)
        event = report["events"][0]
        self.assertEqual(event["old_fact_id"], self.old["id"])
        self.assertEqual(event["new_fact_id"], new["id"])
        self.assertEqual(event["actor"], "reviewer:deploy")
        self.assertEqual(event["request_id"], "correction-1")
        self.assertEqual(event["source_ref"], "user-confirmation:turn-9")
        self.assertEqual(event["policy_version"], "correction-lineage-v1")
        self.assertEqual(len(event["old_content_sha256"]), 64)
        self.assertEqual(len(event["new_content_sha256"]), 64)
        inspected = self.store.inspect(new["id"], principal=self.principal)
        self.assertEqual([item["id"] for item in inspected["history"]], [self.old["id"], new["id"]])

    def test_service_retry_is_idempotent_and_event_is_immutable(self):
        args = {"id": self.old["id"], "content": "Project timeout is 60 seconds",
                "source": "user-confirmation:turn-10", "request_id": "correction-replay"}
        first = self.service.dispatch("correct", args, principal=self.principal)
        self.assertEqual(self.service.dispatch("correct", args, principal=self.principal), first)
        events = self.store.correction_history(self.old["id"], principal=self.principal)["events"]
        self.assertEqual(len(events), 1)
        with self.store._connection(write=True) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE correction_events SET source_ref='changed' WHERE event_id=?", (events[0]["event_id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM correction_events WHERE event_id=?", (events[0]["event_id"],))


if __name__ == "__main__":
    unittest.main()
