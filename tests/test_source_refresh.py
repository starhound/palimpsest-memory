"""Refresh scheduler acceptance tests over real SQLite and credentials."""

import tempfile
import threading
import time
import unittest
from pathlib import Path

from contracts.operations import IdempotencyConflict
from palimpsest.knowledge_sources import KnowledgeSources
from palimpsest.service import Service
from palimpsest.source_refresh import (
    SourceRefreshScheduler,
    record_refresh_run,
    record_refresh_success,
    refresh_lease,
    refresh_status,
    register_refresh_job,
)
from palimpsest.store import Store


class SourceRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "memory.sqlite3"
        self.store = Store(self.path, namespace="test", workspace="work")
        self.service = Service(self.store)
        issued = self.service.security.provision(
            "refresh-owner", "test", "work", "read-write", token="refresh-token"
        )
        self.principal = self.service.security.authenticate("refresh-token")
        self.source_ids = []
        engine = KnowledgeSources(self.store)
        for label in ("alpha",):
            result = engine.dispatch(
                "source_register", {"provider": "local", "label": label}, self.principal
            )
            self.source_ids.append(result["source_id"])
        self.credential_id = issued["credential_id"]

    def add_source(self, label):
        result = KnowledgeSources(self.store).dispatch(
            "source_register", {"provider": "local", "label": label}, self.principal
        )
        self.source_ids.append(result["source_id"])
        return result["source_id"]

    def schedule(self, source_id, interval=30):
        with self.store.transaction() as db:
            register_refresh_job(db, source_id, self.principal, interval)
            db.execute(
                "UPDATE source_refresh_jobs SET next_due=? WHERE source_id=?",
                (time.time() - 1, source_id),
            )

    def read_job(self, source_id):
        with self.store._connection() as db:
            return dict(
                db.execute(
                    "SELECT * FROM source_refresh_jobs WHERE source_id=?", (source_id,)
                ).fetchone()
            )

    def test_refresh_registration_is_explicit_and_reads_are_schema_read_only(self):
        source_id = self.source_ids[0]
        with self.store._connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='source_refresh_jobs'"
                ).fetchone()
            )
            self.assertEqual(refresh_status(db, [source_id]), {})
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='source_refresh_jobs'"
                ).fetchone()
            )

        readonly = Store(self.path, namespace="test", workspace="work", read_only=True)
        scheduler = SourceRefreshScheduler(Service(readonly))
        scheduler.start()
        self.assertIsNone(scheduler.thread)
        with readonly._connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='source_refresh_jobs'"
                ).fetchone()
            )

        self.schedule(source_id)
        job = self.read_job(source_id)
        self.assertEqual(job["credential_id"], self.credential_id)
        self.assertEqual(job["interval_seconds"], 30)

    def test_refresh_history_is_bounded_read_only_and_source_authorized(self):
        source_id = self.source_ids[0]
        with self.store._connection() as db:
            empty = self.service.dispatch(
                "source_refresh_history", {"source_id": source_id}, self.principal
            )
            self.assertEqual(empty["history_state"], "unavailable")
            self.assertFalse(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='source_refresh_runs'"
                ).fetchone()
            )
        with self.store.transaction() as db:
            for index in range(55):
                record_refresh_run(
                    db,
                    source_id,
                    started_at=1_700_000_000 + index,
                    finished_at=1_700_000_001 + index,
                    state=("failed" if index % 3 == 0 else "partial" if index % 3 == 1 else "completed"),
                    revision=f"rev-{index}",
                    metrics={"new_chunks": index, "untrusted": "must not persist"},
                    failure={"code": "provider_unavailable", "detail": "secret token"},
                )
        result = self.service.dispatch(
            "source_refresh_history",
            {"source_id": source_id, "limit": 3},
            self.principal,
        )
        self.assertEqual(result["history_state"], "available")
        self.assertEqual(result["total_runs"], 50)
        self.assertTrue(result["truncated"])
        self.assertEqual(
            result["history_window"],
            "Most recent 50 retained runs; older dropped count unavailable",
        )
        self.assertEqual([run["revision"] for run in result["runs"]], ["rev-54", "rev-53", "rev-52"])
        self.assertEqual(result["runs"][0]["metrics"], {"new_chunks": 54})
        self.assertNotIn("secret", str(result))
        self.assertNotIn("untrusted", str(result))
        with self.store.transaction() as db:
            record_refresh_run(
                db,
                source_id,
                started_at=1_800_000_000,
                state="failed",
                failure={"code": "source_parse_failed", "stage": "parse", "reason": "secret_token_value"},
            )
        latest = self.service.dispatch(
            "source_refresh_history", {"source_id": source_id, "limit": 1}, self.principal
        )
        self.assertIsNone(latest["runs"][0]["failure"].get("reason"))
        self.service.security.provision(
            "other", "test", "work", "read-write", token="other-refresh-token"
        )
        other = self.service.security.authenticate("other-refresh-token")
        from palimpsest.knowledge_sources import AccessDenied

        with self.assertRaises(AccessDenied):
            self.service.dispatch(
                "source_refresh_history", {"source_id": source_id}, other
            )

    def test_same_source_lease_collides_across_store_handles(self):
        source_id = self.source_ids[0]
        self.schedule(source_id)
        second_store = Store(self.path, namespace="test", workspace="work")
        acquired = threading.Event()
        release = threading.Event()

        def holder():
            with refresh_lease(self.store, source_id, self.principal):
                acquired.set()
                release.wait(5)

        thread = threading.Thread(target=holder)
        thread.start()
        self.assertTrue(acquired.wait(2))
        try:
            with self.assertRaises(IdempotencyConflict):
                with refresh_lease(second_store, source_id, self.principal):
                    self.fail("second process entered an already-held lease")
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_stale_lease_cannot_publish_provider_data_or_refresh_cursor(self):
        source_id = self.source_ids[0]
        self.schedule(source_id)
        second_store = Store(self.path, namespace="test", workspace="work")
        with self.store.transaction() as db:
            db.execute("CREATE TABLE provider_publication(source_id TEXT PRIMARY KEY)")
        with refresh_lease(self.store, source_id, self.principal):
            with second_store.transaction() as db:
                db.execute(
                    "UPDATE source_refresh_jobs SET lease_id='replacement',lease_until=? WHERE source_id=?",
                    (time.time() + 30, source_id),
                )
            with self.assertRaises(IdempotencyConflict):
                with self.store.transaction() as db:
                    db.execute(
                        "INSERT INTO provider_publication(source_id) VALUES(?)",
                        (source_id,),
                    )
                    record_refresh_success(db, source_id, self.principal)
            with self.store._connection() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT 1 FROM provider_publication WHERE source_id=?",
                        (source_id,),
                    ).fetchone()
                )

    def test_success_commits_publication_and_next_due_together(self):
        source_id = self.source_ids[0]
        self.schedule(source_id)
        calls = []

        class ProviderService:
            store = self.store
            security = self.service.security

            def dispatch(inner_self, operation, args, principal=None):
                self.assertEqual(operation, "source_refresh")
                calls.append(args["source_id"])
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE knowledge_sources SET generation=generation+1 WHERE id=?",
                        (source_id,),
                    )
                    record_refresh_success(db, source_id, principal)
                return {"generation": 1}

        scheduler = SourceRefreshScheduler(ProviderService())
        self.assertTrue(scheduler.run_once())
        job = self.read_job(source_id)
        self.assertEqual(calls, [source_id])
        self.assertIsNotNone(job["last_success"])
        self.assertGreater(job["next_due"], time.time())
        self.assertIsNone(job["last_error"])
        with self.store._connection() as db:
            generation = db.execute(
                "SELECT generation FROM knowledge_sources WHERE id=?", (source_id,)
            ).fetchone()[0]
        self.assertEqual(generation, 1)

    def test_provider_failure_records_fixed_error_and_backoff_without_diagnostics(self):
        source_id = self.source_ids[0]
        self.schedule(source_id, interval=15)

        class BrokenProvider:
            store = self.store
            security = self.service.security

            def dispatch(inner_self, operation, args, principal=None):
                raise RuntimeError("sensitive credential refresh-token detail")

        scheduler = SourceRefreshScheduler(BrokenProvider())
        self.assertFalse(scheduler.run_once())
        job = self.read_job(source_id)
        self.assertEqual(job["last_error"], "refresh_failed")
        self.assertEqual(job["failures"], 1)
        self.assertGreaterEqual(job["next_due"] - time.time(), 14)
        self.assertNotIn("refresh-token", str(job))
        self.assertNotIn("sensitive credential", str(job))

    def test_failed_refresh_preserves_last_success_timestamp(self):
        source_id = self.source_ids[0]
        self.schedule(source_id)

        class WorkingProvider:
            store = self.store
            security = self.service.security

            def dispatch(inner_self, operation, args, principal=None):
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE knowledge_sources SET generation=generation+1 WHERE id=?",
                        (source_id,),
                    )
                    record_refresh_success(db, source_id, principal)
                return {"generation": 1}

        self.assertTrue(SourceRefreshScheduler(WorkingProvider()).run_once())
        successful_time = self.read_job(source_id)["last_success"]
        with self.store.transaction() as db:
            db.execute(
                "UPDATE source_refresh_jobs SET next_due=? WHERE source_id=?",
                (time.time() - 1, source_id),
            )

        class BrokenProvider:
            store = self.store
            security = self.service.security

            def dispatch(inner_self, operation, args, principal=None):
                raise RuntimeError("temporary provider failure")

        self.assertFalse(SourceRefreshScheduler(BrokenProvider()).run_once())
        failed = self.read_job(source_id)
        self.assertEqual(failed["last_success"], successful_time)
        self.assertIsNotNone(failed["last_attempt"])
        self.assertEqual(failed["last_error"], "refresh_failed")

    def test_revoked_refresh_credential_stops_provider_calls(self):
        source_id = self.source_ids[0]
        self.schedule(source_id)
        self.service.security.provision(
            "scheduler-admin", "test", "work", "admin", token="scheduler-admin-token"
        )
        admin_principal = self.service.security.authenticate("scheduler-admin-token")
        self.service.security.revoke(self.credential_id, actor=admin_principal)

        class MustNotRun:
            store = self.store
            security = self.service.security

            def dispatch(inner_self, *args, **kwargs):
                self.fail("provider ran after the delegated credential was revoked")

        scheduler = SourceRefreshScheduler(MustNotRun())
        self.assertFalse(scheduler.run_once())
        job = self.read_job(source_id)
        self.assertEqual(job["last_error"], "authorization_revoked")
        self.assertGreaterEqual(job["next_due"] - time.time(), 3599)

    def test_due_sources_are_served_fairly_without_immediate_replay(self):
        first = self.source_ids[0]
        second = self.add_source("beta")
        self.schedule(first)
        self.schedule(second)
        order = []

        class ProviderService:
            store = self.store
            security = self.service.security

            def dispatch(inner_self, operation, args, principal=None):
                source_id = args["source_id"]
                order.append(source_id)
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE knowledge_sources SET generation=generation+1 WHERE id=?",
                        (source_id,),
                    )
                    record_refresh_success(db, source_id, principal)
                return {"generation": 1}

        scheduler = SourceRefreshScheduler(ProviderService())
        self.assertTrue(scheduler.run_once())
        self.assertTrue(scheduler.run_once())
        self.assertFalse(scheduler.run_once())
        self.assertCountEqual(order, [first, second])
        self.assertGreater(self.read_job(first)["next_due"], time.time())
        self.assertGreater(self.read_job(second)["next_due"], time.time())

    def test_worker_waits_between_empty_polls_after_success(self):
        source_id = self.source_ids[0]
        self.schedule(source_id)
        calls = []

        class ProviderService:
            store = self.store
            security = self.service.security

            def dispatch(inner_self, operation, args, principal=None):
                calls.append(args["source_id"])
                with self.store.transaction() as db:
                    record_refresh_success(db, source_id, principal)
                return {"generation": 1}

        class RecordingStopEvent:
            def __init__(inner_self):
                inner_self.event = threading.Event()
                inner_self.waits = []

            def is_set(inner_self):
                return inner_self.event.is_set()

            def wait(inner_self, timeout=None):
                inner_self.waits.append(timeout)
                inner_self.event.set()
                return True

            def set(inner_self):
                inner_self.event.set()

        scheduler = SourceRefreshScheduler(ProviderService())
        stop_event = RecordingStopEvent()
        scheduler.stop_event = stop_event
        scheduler.start()
        scheduler.thread.join(3)
        self.assertFalse(scheduler.thread.is_alive())
        self.assertEqual(calls, [source_id])
        self.assertEqual(stop_event.waits, [5])


if __name__ == "__main__":
    unittest.main()
