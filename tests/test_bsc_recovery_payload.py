"""Canonical recovery must commit derived BSC payloads, not merely row counts."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from palimpsest import recovery_drill as recovery
from palimpsest.client import LocalClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

# Rollback admission probes the pinned historical reader, whose commit lives in
# upstream ancestry absent from a public source-only snapshot. Report that
# absence explicitly instead of asserting on an unrelated "unknown" result.
READER_UNAVAILABLE = (
    "pinned rollback reader commit %s is not present in this source-only "
    "snapshot" % recovery.ROLLBACK_READER_COMMIT
)


def pinned_reader_available():
    checkout = Path(__file__).resolve().parents[1]
    try:
        probe = subprocess.run(
            ["git", "-C", str(checkout), "cat-file", "-e",
             recovery.ROLLBACK_READER_COMMIT + "^{commit}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except OSError:
        return False
    return probe.returncode == 0


class BscRecoveryPayloadTests(unittest.TestCase):
    def require_pinned_reader(self):
        if not pinned_reader_available():
            self.skipTest(READER_UNAVAILABLE)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source.db"
        self.backup = self.root / "backup.db"
        self.evidence = self.root / "evidence.json"
        self.restored = self.root / "restored.db"
        self.store = Store(self.source)
        self.identity = self.store.health()["database_identity"]
        self.actor = Identity("reader", "fixture", "global")
        self.client = LocalClient(Service(self.store), self.actor)
        self.fact = remember_verified(
            self.store, "Cedar owner Mira review approve", "synthetic-recovery"
        )
        self.association = self.client.bsc_put_association(
            "Cedar", "owner", "Mira", memory_id=self.fact["id"], dimensions=256
        )
        self.sequence = self.client.bsc_put_sequence(
            ["review", "approve"], memory_id=self.fact["id"], dimensions=256
        )
        self.rebuild_args = {"request_id": "original-rebuild"}
        self.receipt = self.client.bsc_rebuild_projections(**self.rebuild_args)

    def save(self):
        return recovery.backup(
            self.source,
            self.backup,
            self.evidence,
            expected_database_id=self.identity,
        )

    def restore(self):
        return recovery.restore_drill(
            self.backup,
            self.restored,
            self.evidence,
            expected_database_id=self.identity,
        )

    def queries(self, store):
        return (
            store.bsc_query_association("Cedar", "owner", ["Mira"], dimensions=256),
            store.bsc_query_sequence(["review", "approve"], dimensions=256),
        )

    def test_existing_canonical_roundtrip_preserves_bindings_receipts_and_reads(self):
        expected = self.queries(self.store)
        self.assertTrue(expected[0])
        self.assertTrue(expected[1])
        saved = self.save()
        restored_report = self.restore()
        self.assertEqual(saved["snapshot"], restored_report["snapshot"])
        restored = Store(self.restored)
        self.assertEqual(restored.health()["database_identity"], self.identity)
        self.assertEqual(self.queries(restored), expected)
        local = LocalClient(Service(restored), self.actor)
        later = remember_verified(restored, "Later document", "synthetic-recovery")
        self.assertEqual(
            local.bsc_rebuild_projections(**self.rebuild_args), self.receipt
        )
        with restored.read_connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM bsc_projections WHERE memory_id=?",
                    (later["id"],),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_rebuild_projections' AND outcome='ok'"
                ).fetchone()[0],
                1,
            )
        restored.forget(self.fact["id"])
        self.assertEqual(self.queries(restored), ([], []))

    def test_backup_refuses_same_count_projection_vector_drift_after_copy(self):
        original = recovery._copy

        def drift(source, destination, check):
            original(source, destination, check)
            with closing(sqlite3.connect(destination)) as db:
                db.execute(
                    "UPDATE bsc_projections SET vector_hex=? WHERE id=?",
                    ("0" * 64, self.association["id"]),
                )
                db.commit()

        with patch.object(recovery, "_copy", side_effect=drift):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                self.save()
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.evidence.exists())

    def fault(self, statement, parameters=(), *, restore=False):
        if restore:
            self.save()
        original = recovery._copy

        def drift(source, destination, check):
            original(source, destination, check)
            with closing(sqlite3.connect(destination)) as db:
                # Change payload only, retaining the complete schema fingerprint.
                triggers = db.execute(
                    "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
                ).fetchall()
                for name, _ in triggers:
                    db.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
                db.execute(statement, parameters)
                for _, ddl in triggers:
                    db.execute(ddl)
                db.commit()

        before = self.source.read_bytes()
        retained = (
            (self.backup.read_bytes(), self.evidence.read_bytes()) if restore else None
        )
        with patch.object(recovery, "_copy", side_effect=drift):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                self.restore() if restore else self.save()
        self.assertEqual(self.source.read_bytes(), before)
        self.assertFalse(self.restored.exists())
        if retained is None:
            self.assertFalse(self.backup.exists())
            self.assertFalse(self.evidence.exists())
        else:
            self.assertEqual(
                (self.backup.read_bytes(), self.evidence.read_bytes()), retained
            )
        self.assertEqual(list(self.root.glob(".recovery-*")), [])

    def test_backup_refuses_same_count_source_binding_drift(self):
        self.fault("UPDATE bsc_source_bindings_v1 SET content_sha256=?", ("f" * 64,))

    def test_backup_refuses_same_count_document_vector_drift(self):
        self.fault(
            "UPDATE bsc_projections SET vector_hex=? WHERE kind='document'",
            ("0" * 2048,),
        )

    def test_backup_refuses_same_count_original_receipt_drift(self):
        self.fault(
            "UPDATE requests SET result_json=? WHERE request_id='original-rebuild'",
            ('{"rebuilt_count":999,"active_count":999}',),
        )

    def test_backup_refuses_same_count_audit_payload_drift(self):
        self.fault(
            "UPDATE audit_events SET resource='changed' WHERE operation='bsc_rebuild_projections'"
        )

    def test_restore_refuses_same_count_projection_drift_without_changing_backup(self):
        self.fault(
            "UPDATE bsc_projections SET vector_hex=? WHERE id=?",
            ("0" * 64, self.sequence["id"]),
            restore=True,
        )

    def test_restore_refuses_same_count_binding_drift_without_changing_backup(self):
        self.fault(
            "UPDATE bsc_source_bindings_v1 SET content_sha256=?",
            ("f" * 64,),
            restore=True,
        )

    def test_native_blob_projection_payloads_are_committed(self):
        literal = remember_verified(
            self.store, "Juniper | owner | Niko", "synthetic-recovery"
        )
        step = remember_verified(
            self.store, "Juniper | step:0 | Review", "synthetic-recovery"
        )
        self.store.bsc_rebuild([literal["id"], step["id"]])
        self.fault("UPDATE native_bsa_projection SET binding=?", (bytes(1024),))

    def test_success_manifest_has_only_fixed_table_names_and_digests(self):
        literal = remember_verified(
            self.store, "Juniper | owner | Niko", "synthetic-recovery"
        )
        step = remember_verified(
            self.store, "Juniper | step:0 | Review", "synthetic-recovery"
        )
        self.store.bsc_rebuild([literal["id"], step["id"]])
        saved = self.save()
        commitments = saved["snapshot"]["bsc_recovery_payload_sha256"]
        self.assertEqual(
            set(commitments),
            {
                "bsc_projections",
                "bsc_source_bindings_v1",
                "requests",
                "audit_events",
                "native_bsc_projection",
                "native_bsa_projection",
                "native_bsq_projection",
            },
        )
        for digest in commitments.values():
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
        serialized = json.dumps(saved)
        for text in ("Cedar", "Mira", "Juniper", "Niko", "review", "original-rebuild"):
            self.assertNotIn(text, serialized)
        self.restore()
        restored = Store(self.restored)
        self.assertEqual(
            restored.bsc_association_recall("Juniper", "owner")["results"][0]["value"],
            "Niko",
        )
        self.assertEqual(
            restored.bsc_sequence_recall("Juniper")["results"][0]["value"], "Review"
        )

    def test_old_manifest_version_refuses_before_output(self):
        report = self.save()
        report["version"] = "palimpsest-recovery-v3"
        self.evidence.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "version"):
            self.restore()
        self.assertFalse(self.restored.exists())

    def test_cli_backup_restore_and_wrong_identity(self):
        for operation, source, destination, identity, expected_exit in (
            ("backup", self.source, self.backup, "wrong", 1),
            ("backup", self.source, self.backup, self.identity, 0),
            ("restore-drill", self.backup, self.restored, self.identity, 0),
        ):
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "palimpsest.recovery_drill",
                    operation,
                    str(source),
                    str(destination),
                    "--evidence",
                    str(self.evidence),
                    "--expected-database-id",
                    identity,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, expected_exit, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "error" if expected_exit else "verified")
            if not expected_exit:
                self.assertEqual(report["version"], "palimpsest-recovery-v4")
                self.assertIn("bsc_recovery_payload_sha256", report["snapshot"])
        self.assertEqual(self.queries(Store(self.restored)), self.queries(self.store))

    def test_restored_expired_source_not_reauthorized(self):
        self.save()
        self.restore()
        restored = Store(self.restored)
        self.assertTrue(self.queries(restored)[0])
        Service(restored).research.set_retention(
            self.fact["id"], "2000-01-01T00:00:00Z"
        )
        self.assertEqual(self.queries(restored), ([], []))
        self.assertEqual(
            LocalClient(Service(restored), self.actor).bsc_rebuild_projections(
                **self.rebuild_args
            ),
            self.receipt,
        )
        self.assertEqual(self.queries(restored), ([], []))

    def test_same_count_later_source_commit_does_not_change_pinned_backup(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        original = recovery._copy
        before = self.queries(self.store)

        def changed(source, destination, check):
            with closing(sqlite3.connect(self.source)) as db:
                db.execute(
                    "UPDATE bsc_projections SET vector_hex=? WHERE id=?",
                    ("0" * 64, self.association["id"]),
                )
                db.commit()
            return original(source, destination, check)

        with patch.object(recovery, "_copy", side_effect=changed):
            self.save()
        self.restore()
        self.assertEqual(self.queries(Store(self.restored)), before)

    def test_restored_changed_source_snapshot_remains_withheld(self):
        self.save()
        self.restore()
        restored = Store(self.restored)
        self.assertTrue(self.queries(restored)[0])
        with restored._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET content=? WHERE id=?",
                ("Cedar owner Niko revise defer", self.fact["id"]),
            )
        self.assertTrue(restored.provenance_inspect(self.fact["id"])["eligible"])
        self.assertEqual(self.queries(restored), ([], []))
        self.assertEqual(
            LocalClient(Service(restored), self.actor).bsc_rebuild_projections(
                **self.rebuild_args
            ),
            self.receipt,
        )
        self.assertEqual(self.queries(restored), ([], []))

    def test_reconciliation_original_receipt_survives_canonical_restore(self):
        from palimpsest.bsc_binding_reconciliation import reconcile_bindings

        orphan = self.association["id"]
        with self.store._connection(write=True) as db:
            db.execute("DELETE FROM bsc_projections WHERE id=?", (orphan,))
        args = dict(apply=True, actor="operator-a", request_id="original-cleanup")
        receipt = reconcile_bindings(
            Store(self.source, initialize=False), self.identity, [orphan], **args
        )
        self.assertEqual(receipt["deleted_count"], 1)
        self.save()
        self.restore()
        restored = Store(self.restored)
        # Original replay cannot remove a later recreated metadata row.
        with restored._connection(write=True) as db:
            db.execute(
                "INSERT INTO bsc_source_bindings_v1 VALUES(?,?,?,?,?,?)",
                (
                    orphan,
                    self.identity,
                    restored.namespace,
                    restored.workspace,
                    self.fact["id"],
                    "f" * 64,
                ),
            )
        self.assertEqual(
            reconcile_bindings(
                Store(self.restored, initialize=False), self.identity, [orphan], **args
            ),
            receipt,
        )
        with restored.read_connection() as db:
            self.assertIsNotNone(
                db.execute(
                    "SELECT 1 FROM bsc_source_bindings_v1 WHERE projection_id=?",
                    (orphan,),
                ).fetchone()
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE request_id='original-cleanup' AND operation='bsc_reconcile_bindings' AND outcome='success'"
                ).fetchone()[0],
                1,
            )

    def test_rollback_guard_refuses_readable_old_reader_with_experimental_bsc(self):
        self.require_pinned_reader()
        self.save()
        report = recovery.rollback_check(
            self.backup, self.evidence, expected_database_id=self.identity
        )
        self.assertEqual(report["status"], "refused")
        self.assertEqual(report["old_reader_admission"], "readable")
        self.assertEqual(
            report["refusal_reason"], "experimental_bsc_policy_not_supported"
        )
        self.assertFalse(report["rollback_supported"])
        self.assertTrue(report["inputs_unchanged"])
        self.assertEqual(report["reader_commit"], recovery.ROLLBACK_READER_COMMIT)

    def test_optional_absent_table_differs_from_empty_table(self):
        first = self.save()["snapshot"]["bsc_recovery_payload_sha256"]
        self.assertNotIn("native_bsa_projection", first)
        literal = remember_verified(
            self.store, "Juniper | owner | Niko", "synthetic-recovery"
        )
        self.store.bsc_rebuild([literal["id"]])
        self.store.forget(literal["id"])
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM native_bsa_projection").fetchone()[0],
                0,
            )
        with closing(recovery._connect(self.source, recovery._deadline(30))) as db:
            current = recovery._inventory(db, self.identity)[
                "bsc_recovery_payload_sha256"
            ]
        self.assertIn("native_bsa_projection", current)
        self.assertNotEqual(first, current)

    def test_cli_rollback_refuses_policy_gap_with_exit_two(self):
        self.require_pinned_reader()
        self.save()
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.recovery_drill",
                "rollback-check",
                str(self.backup),
                "--evidence",
                str(self.evidence),
                "--expected-database-id",
                self.identity,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "refused")
        self.assertEqual(report["old_reader_admission"], "readable")
        self.assertFalse(report["rollback_supported"])

    def test_empty_experimental_table_keeps_actual_old_reader_admission(self):
        self.require_pinned_reader()
        source = self.root / "empty.db"
        store = Store(source)
        identity = store.health()["database_identity"]
        backup, evidence = self.root / "empty-backup.db", self.root / "empty.json"
        recovery.backup(source, backup, evidence, expected_database_id=identity)
        report = recovery.rollback_check(
            backup, evidence, expected_database_id=identity
        )
        self.assertEqual(report["status"], "readable")
        self.assertEqual(report["old_reader_admission"], "readable")
        self.assertIsNone(report["refusal_reason"])
        self.assertTrue(report["rollback_supported"])
