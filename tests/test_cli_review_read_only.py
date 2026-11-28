"""Memory review must not create or initialize SQLite; real CLI subprocesses."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class MemoryReviewReadOnlyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "memory.db"

    def cli(self, operation, identifier, path=None, workspace="study"):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(path or self.path),
                "--namespace",
                "cli-review",
                "--workspace",
                workspace,
                operation,
                identifier,
            ],
            env={
                k: v for k, v in os.environ.items() if not k.startswith("PALIMPSEST_")
            },
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_missing_database_review_refuses_before_creating_parent(self):
        for operation in ("inspect", "provenance-inspect", "correction_history"):
            with self.subTest(operation=operation):
                missing = self.path.parent / operation / "memory.db"
                result = self.cli(operation, "absent-fact", path=missing)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(
                    missing.parent.exists(),
                    "review created a parent/database before refusal",
                )
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr.strip(), "error: existing memory database required"
                )

    def test_uninitialized_service_schema_refuses_without_initialization(self):
        from palimpsest.store import Store
        from tests.retention_fixtures import remember_verified

        store = Store(self.path, namespace="cli-review", workspace="study")
        fact = remember_verified(store, "Cedar | owner | Mira", "synthetic:review")
        snapshot = self.path.read_bytes()
        for operation in ("inspect", "provenance-inspect", "correction_history"):
            with self.subTest(operation=operation):
                result = self.cli(operation, fact["id"])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("incompatible Service extension schema", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.path.read_bytes(), snapshot)

    def test_existing_service_review_preserves_bytes_and_correction_evidence(self):
        from palimpsest.service import Service
        from palimpsest.store import Store
        from tests.retention_fixtures import remember_verified

        store = Store(self.path, namespace="cli-review", workspace="study")
        service = Service(store)
        before = remember_verified(store, "Cedar | owner | Mira", "synthetic:review")
        after = service.dispatch(
            "correct",
            {
                "id": before["id"],
                "content": "Cedar | owner | Tess",
                "source": "synthetic:correction",
                "request_id": "correct-review",
            },
        )
        snapshot = self.path.read_bytes()
        for operation in ("inspect", "provenance-inspect", "correction_history"):
            with self.subTest(operation=operation):
                result = self.cli(operation, after["id"])
                self.assertEqual(result.returncode, 0, result.stderr)
                packet = json.loads(result.stdout)
                self.assertEqual(
                    self.path.read_bytes(),
                    snapshot,
                    "review wrote into an existing evidence database",
                )
                if operation == "inspect":
                    self.assertEqual(packet["content"], "Cedar | owner | Tess")
                elif operation == "provenance-inspect":
                    self.assertEqual(packet["classification"], "verified")
                else:
                    self.assertEqual(packet["event_count"], 1)
                    self.assertEqual(packet["events"][0]["old_fact_id"], before["id"])
                    self.assertEqual(packet["events"][0]["new_fact_id"], after["id"])

    def test_review_connections_use_actual_sqlite_read_only_mode(self):
        from palimpsest.service import Service
        from palimpsest.store import Store
        from tests.retention_fixtures import remember_verified

        store = Store(self.path, namespace="cli-review", workspace="study")
        Service(store)
        fact = remember_verified(store, "Cedar | owner | Mira", "synthetic:review")
        report = self.path.with_suffix(".connections.json")
        for operation in ("inspect", "provenance-inspect", "correction_history"):
            # Python's audit event observes the actual sqlite3 connection URI;
            # the operation and database are real, not a mocked Store/Service.
            probe = (
                "import json,runpy,sys; from pathlib import Path; connections=[]; "
                "sys.addaudithook(lambda event,args: connections.append(str(args[0])) "
                "if event=='sqlite3.connect' else None); "
                "sys.argv=['palimpsest','--db',"
                + repr(str(self.path))
                + ",'--namespace','cli-review','--workspace','study',"
                + repr(operation)
                + ","
                + repr(fact["id"])
                + "]; "
                "runpy.run_module('palimpsest.cli',run_name='__main__'); "
                "Path(" + repr(str(report)) + ").write_text(json.dumps(connections))"
            )
            result = subprocess.run(
                [sys.executable, "-c", probe],
                capture_output=True,
                text=True,
                timeout=15,
                env={
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith("PALIMPSEST_")
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            json.loads(result.stdout)
            connections = json.loads(report.read_text())
            self.assertTrue(connections)
            self.assertTrue(
                all(
                    uri.startswith("file:") and uri.endswith("?mode=ro")
                    for uri in connections
                ),
                connections,
            )

    def test_foreign_scope_and_invalid_existing_database_leave_bytes_unchanged(self):
        from palimpsest.service import Service
        from palimpsest.store import Store
        from tests.retention_fixtures import remember_verified

        store = Store(self.path, namespace="cli-review", workspace="study")
        Service(store)
        fact = remember_verified(
            store, "Cedar | owner | Mira", "synthetic:review", visibility="workspace"
        )
        snapshot = self.path.read_bytes()
        for operation in ("inspect", "provenance-inspect", "correction_history"):
            with self.subTest(operation=operation):
                refused = self.cli(operation, fact["id"], workspace="foreign")
                self.assertNotEqual(refused.returncode, 0)
                self.assertNotIn(fact["content"], refused.stdout + refused.stderr)
                self.assertEqual(self.path.read_bytes(), snapshot)
                invalid = self.path.with_name("invalid.db")
                invalid.write_bytes(b"not a SQLite database")
                result = self.cli(operation, fact["id"], path=invalid)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertEqual(invalid.read_bytes(), b"not a SQLite database")

    def test_forgotten_correction_history_keeps_redaction_without_writes(self):
        from palimpsest.service import Service
        from palimpsest.store import Store
        from tests.retention_fixtures import remember_verified

        store = Store(self.path, namespace="cli-review", workspace="study")
        service = Service(store)
        fact = remember_verified(store, "Cedar | owner | Mira", "synthetic:review")
        after = service.dispatch(
            "correct",
            {
                "id": fact["id"],
                "content": "Cedar | owner | Tess",
                "source": "synthetic:review",
            },
        )
        service.dispatch("forget", {"id": after["id"], "request_id": "forget-review"})
        snapshot = self.path.read_bytes()
        result = self.cli("correction_history", after["id"])
        self.assertEqual(result.returncode, 0, result.stderr)
        packet = json.loads(result.stdout)
        self.assertEqual(packet["event_count"], 1)
        self.assertEqual(packet["events"][0]["field_diff"]["fields"], {})
        self.assertEqual(packet["events"][0]["field_diff"]["status"], "unavailable")
        self.assertEqual(self.path.read_bytes(), snapshot)
