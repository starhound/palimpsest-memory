"""Disposable public-command checks for scoped BSC recovery-state drift."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from palimpsest import recovery_current_state as comparison
from palimpsest import recovery_drill
from palimpsest.client import LocalClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class RecoveryBscCurrentStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source.db"
        self.backup = self.root / "backup.db"
        self.evidence = self.root / "backup.json"
        self.store = Store(self.source)
        self.identity = self.store.health()["database_identity"]
        self.fact = remember_verified(self.store, "Cedar owner Mira", "synthetic-bsc-recovery")
        self.client = LocalClient(Service(self.store), Identity("reader", "fixture", "global"))
        self.association = self.client.bsc_put_association(
            "Cedar", "owner", "Mira", memory_id=self.fact["id"], dimensions=256)
        self.client.bsc_rebuild_projections(request_id="synthetic-rebuild")
        self.save()

    def save(self):
        for path in (self.backup, self.evidence):
            if path.exists():
                path.unlink()
        recovery_drill.backup(self.source, self.backup, self.evidence,
                              expected_database_id=self.identity)

    def cli(self, *extra):
        return subprocess.run([
            sys.executable, "scripts/compare_recovery_state.py",
            "--backup", str(self.backup), "--evidence", str(self.evidence),
            "--current", str(self.source), "--expected-database-id", self.identity,
            "--namespace", self.store.namespace, "--workspace", self.store.workspace,
            *extra,
        ], capture_output=True, text=True, timeout=30)

    def compare(self, **extra):
        return comparison.compare_current_state(
            self.backup, self.evidence, self.source, expected_database_id=self.identity,
            namespace=self.store.namespace, workspace=self.store.workspace, **extra)

    def test_real_cli_blocks_same_count_experimental_vector_drift(self):
        control = self.cli()
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertEqual(json.loads(control.stdout)["status"], "unchanged")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE bsc_projections SET vector_hex=? WHERE id=?",
                       ("0" * 64, self.association["id"]))
        before = tuple(p.read_bytes() for p in (self.source, self.backup, self.evidence))
        result = self.cli()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["counts"]["changed"], 0)
        self.assertEqual(report["bsc_state"]["changed_tables"], ["bsc_projections"])
        self.assertFalse(report["promotion_authorized"])
        self.assertFalse(report["complete_deletion_history_proven"])
        self.assertEqual(before, tuple(p.read_bytes() for p in (self.source, self.backup, self.evidence)))
        for private in ("Cedar", "Mira", self.fact["id"], self.association["id"], "synthetic-rebuild"):
            self.assertNotIn(private, result.stdout)

    def test_source_binding_same_count_hash_drift_blocks(self):
        self.assertEqual(self.compare()["status"], "unchanged")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE bsc_source_bindings_v1 SET content_sha256=? WHERE projection_id=?",
                       ("f" * 64, self.association["id"]))
        report = self.compare()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["bsc_state"]["changed_tables"], ["bsc_source_bindings_v1"])

    def test_native_projection_same_count_blob_drift_blocks(self):
        self.store.bsc_rebuild([self.fact["id"]])
        self.save()
        self.assertEqual(self.compare()["status"], "unchanged")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE native_bsc_projection SET vector=? WHERE fact_id=?",
                       (bytes(1024), self.fact["id"]))
        report = self.compare()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["bsc_state"]["changed_tables"], ["native_bsc_projection"])

    def test_native_role_and_sequence_payload_drift_blocks(self):
        for text, table in (("Juniper | owner | Niko", "native_bsa_projection"),
                            ("Juniper | step:0 | Review", "native_bsq_projection")):
            with self.subTest(table=table):
                fact = remember_verified(self.store, text, "synthetic-bsc-recovery")
                self.store.bsc_rebuild([fact["id"]])
                self.save()
                self.assertEqual(self.compare()["status"], "unchanged")
                with self.store._connection(write=True) as db:
                    db.execute(f"UPDATE {table} SET binding=? WHERE fact_id=?",
                               (bytes(1024), fact["id"]))
                report = self.compare()
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["bsc_state"]["changed_tables"], [table])

    def test_audit_linked_original_maintenance_receipt_drift_blocks(self):
        self.assertEqual(self.compare()["status"], "unchanged")
        with self.store._connection(write=True) as db:
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM audit_events WHERE request_id='synthetic-rebuild' "
                "AND operation='bsc_rebuild_projections'").fetchone())
            count = db.execute("UPDATE requests SET result_json=? WHERE request_id=?",
                               ('{"rebuilt_count":999,"active_count":999}', "synthetic-rebuild")).rowcount
            self.assertEqual(count, 1)
        result = self.cli()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["bsc_state"]["changed_tables"], ["requests"])

    def test_same_count_bsc_audit_payload_drift_blocks(self):
        with self.store._connection(write=True) as db:
            triggers = db.execute("SELECT name,sql FROM sqlite_master WHERE tbl_name='audit_events' AND type='trigger'").fetchall()
            for name, _ in triggers:
                db.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
            db.execute("UPDATE audit_events SET resource='changed' WHERE request_id='synthetic-rebuild'")
            for _, ddl in triggers:
                db.execute(ddl)
        report = self.compare()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["bsc_state"]["changed_tables"], ["audit_events"])

    def test_unowned_native_projection_refuses_unknown_scope(self):
        self.store.bsc_rebuild([self.fact["id"]])
        self.save()
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO native_bsc_projection SELECT 'unowned',identity,vector,vector_sha256 "
                       "FROM native_bsc_projection WHERE fact_id=?", (self.fact["id"],))
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["error"], "recovery_comparison_refused")

    def test_foreign_scoped_rows_and_receipts_do_not_block(self):
        other = Store(self.source, namespace="foreign", workspace="other")
        fact = remember_verified(other, "Foreign | owner | Hidden", "synthetic-foreign")
        other.bsc_rebuild([fact["id"]])
        client = LocalClient(Service(other), Identity("reader", "foreign-fixture", "other"))
        assoc = client.bsc_put_association("Foreign", "owner", "Hidden",
                                          memory_id=fact["id"], dimensions=256)
        client.bsc_rebuild_projections(request_id="foreign-rebuild")
        self.save()
        with other._connection(write=True) as db:
            db.execute("UPDATE native_bsc_projection SET vector=? WHERE fact_id=?", (bytes(1024), fact["id"]))
            db.execute("UPDATE bsc_projections SET vector_hex=? WHERE id=?", ("0" * 64, assoc["id"]))
            db.execute("UPDATE bsc_source_bindings_v1 SET content_sha256=? WHERE projection_id=?",
                       ("f" * 64, assoc["id"]))
            db.execute("UPDATE requests SET result_json='{}' WHERE request_id='foreign-rebuild'")
        self.assertEqual(self.compare()["status"], "unchanged")

    def test_native_absent_and_present_empty_are_distinct(self):
        self.store.bsc_rebuild([self.fact["id"]])
        with self.store._connection(write=True) as db:
            db.execute("DELETE FROM native_bsc_projection")
        report = self.compare()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["bsc_state"]["changed_tables"], ["native_bsc_projection"])

    def test_binding_absent_and_present_empty_are_distinct(self):
        from palimpsest.bsc_source_binding import DDL
        self.source = self.root / "fresh.db"
        self.store = Store(self.source)
        self.identity = self.store.health()["database_identity"]
        remember_verified(self.store, "Fresh scoped evidence", "synthetic-fresh")
        self.save()
        with self.store._connection(write=True) as db:
            db.execute(DDL)
        self.assertEqual(self.compare()["bsc_state"]["changed_tables"], ["bsc_source_bindings_v1"])

    def test_bsc_row_bound_refuses_instead_of_partial_unchanged(self):
        result = self.cli("--max-rows", "1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["error"], "recovery_comparison_refused")

    def test_bsc_payload_bound_checked_before_payload_select(self):
        statements = []
        with self.store.read_connection() as db:
            db.set_trace_callback(statements.append)
            try:
                with patch.object(comparison, "MAX_PAYLOAD_BYTES", 64):
                    with self.assertRaisesRegex(ValueError, "bound"):
                        comparison._bsc_state(db, self.store.namespace, self.store.workspace, 10000, lambda: None)
            finally:
                db.set_trace_callback(None)
        self.assertFalse(any('SELECT * FROM "bsc_projections"' in sql for sql in statements))

    def test_missing_and_added_projection_rows_block(self):
        with self.store._connection(write=True) as db:
            db.execute("DELETE FROM bsc_projections WHERE id=?", (self.association["id"],))
        self.assertEqual(self.compare()["bsc_state"]["changed_tables"], ["bsc_projections"])
        self.save()
        self.client.bsc_put_association("Cedar", "owner", "Mira", memory_id=self.fact["id"], dimensions=256)
        self.assertIn("bsc_projections", self.compare()["bsc_state"]["changed_tables"])

    def test_pinned_bsc_snapshot_and_next_call_observes_late_mutation(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        original = comparison._bsc_state
        calls = []

        def late(*args):
            result = original(*args)
            calls.append(True)
            if len(calls) == 2:
                with self.store._connection(write=True) as db:
                    db.execute("UPDATE bsc_projections SET vector_hex=? WHERE id=?",
                               ("0" * 64, self.association["id"]))
            return result

        with patch.object(comparison, "_bsc_state", side_effect=late):
            self.assertEqual(self.compare()["status"], "unchanged")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.compare()["bsc_state"]["changed_tables"], ["bsc_projections"])

    def test_incompatible_optional_schema_refuses_without_mutation(self):
        with self.store._connection(write=True) as db:
            db.execute("ALTER TABLE bsc_source_bindings_v1 ADD COLUMN extra TEXT")
        before = self.source.read_bytes()
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(before, self.source.read_bytes())

    def test_no_optional_tables_initialized_by_comparison(self):
        before = self.source.read_bytes()
        with self.store.read_connection() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='native_bsc_projection'").fetchone())
        self.assertEqual(self.cli().returncode, 0)
        self.assertEqual(before, self.source.read_bytes())

    def test_unscoped_direct_receipts_explicitly_not_certified(self):
        self.store.bsc_rebuild_projections(request_id="direct-store-rebuild")
        self.save()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE requests SET result_json='{}' WHERE request_id='direct-store-rebuild'")
        report = self.compare()
        self.assertEqual(report["status"], "unchanged")
        self.assertFalse(report["bsc_state"]["unscoped_receipts_compared"])
        self.assertFalse(report["full_engine_state_compared"])
