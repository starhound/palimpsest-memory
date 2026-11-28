import sqlite3
import tempfile
import unittest
from pathlib import Path

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class StaleRevalidationEventTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "memory.sqlite3", namespace="n", workspace="w")
        self.service = Service(self.store)
        self.principal = Identity("reviewer", "deploy", "w")
        self.fact = self.store.remember("stable source fact", "source:ref")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_ref=?,provenance_hash=?,provenance_version=? WHERE id=?", ("source:ref", "hash-v1", "v1", self.fact["id"]))

    def test_events_preserve_transition_evidence_actor_and_replay_idempotently(self):
        first = self.store.stale_revalidate(self.fact["id"], source_ref="source:ref", source_hash="hash-v1", source_version="v1", request_id="stale-1", principal=self.principal)
        replay = self.store.stale_revalidate(self.fact["id"], source_ref="source:ref", source_hash="hash-v1", source_version="v1", request_id="stale-1", principal=self.principal)
        self.assertEqual(first, replay)
        report = self.store.stale_revalidation_events(self.fact["id"], principal=self.principal)
        self.assertEqual(len(report["events"]), 1)
        event = report["events"][0]
        self.assertEqual(event["prior_state"], "current")
        self.assertEqual(event["new_state"], "revalidated")
        self.assertEqual(event["actor"], "reviewer:deploy")
        self.assertEqual(event["request_id"], "stale-1")
        self.assertEqual(event["policy_version"], "stale-revalidation-v2")
        self.assertEqual(event["evidence"]["before"]["provenance_hash"], "hash-v1")
        self.assertEqual(event["evidence"]["supplied"]["source_hash"], "hash-v1")
        with self.store._connection(write=True) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE stale_revalidation_events SET new_state='superseded' WHERE event_id=?", (event["event_id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM stale_revalidation_events WHERE event_id=?", (event["event_id"],))

    def test_direct_store_rejects_changed_payload_for_reused_request_id(self):
        self.store.stale_revalidate(self.fact["id"], source_hash="hash-v1", request_id="stale-conflict")
        with self.assertRaises(IdempotencyConflict):
            self.store.stale_revalidate(self.fact["id"], source_hash="changed", request_id="stale-conflict")

    def test_service_without_request_id_records_each_transition(self):
        for extra in ({}, {"request_id": None}):
            with self.subTest(extra=extra):
                args = {"id": self.fact["id"], "source_hash": "hash-v1", **extra}
                before = self.store.stale_revalidation_events(self.fact["id"])["event_count"]
                first = self.service.dispatch("stale_revalidate", args, principal=self.principal)
                second = self.service.dispatch("stale_revalidate", args, principal=self.principal)
                self.assertEqual(first["outcome"], "revalidated")
                self.assertEqual(second["outcome"], "revalidated")
                self.assertNotEqual(first["event_id"], second["event_id"])
                report = self.store.stale_revalidation_events(self.fact["id"])
                self.assertEqual(report["event_count"], before + 2)
                self.assertTrue(all(event["request_id"] is None for event in report["events"]))
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM requests").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM audit_events WHERE operation='stale_revalidate' AND outcome='ok' AND request_id IS NULL").fetchone()[0], 4)

    def test_service_retry_creates_one_event_and_rejects_conflicting_reuse(self):
        args = {"id": self.fact["id"], "source_hash": "hash-v1", "request_id": "service-stale-1"}
        first = self.service.dispatch("stale_revalidate", args, principal=self.principal)
        self.assertEqual(self.service.dispatch("stale_revalidate", args, principal=self.principal), first)
        report = self.store.stale_revalidation_events(self.fact["id"], principal=self.principal)
        self.assertEqual(len(report["events"]), 1)
        self.assertEqual(report["events"][0]["request_id"], "service-stale-1")
        self.assertEqual(report["events"][0]["event_id"], first["event_id"])
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM requests WHERE request_id=?", (args["request_id"],)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM audit_events WHERE request_id=? AND outcome='ok'", (args["request_id"],)).fetchone()[0], 1)
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch("stale_revalidate", dict(args, source_hash="different"), principal=self.principal)
        self.assertEqual(self.store.stale_revalidation_events(self.fact["id"]), report)
        self.assertEqual(self.store.stale_inspect(self.fact["id"])["status"], "revalidated")


if __name__ == "__main__":
    unittest.main()
