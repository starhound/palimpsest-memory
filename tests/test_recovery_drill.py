"""Issue #49: isolated recovery artifacts only; never use deployment data."""
import base64
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from palimpsest import recovery_drill as recovery
from palimpsest.store import Store


class RecoveryDrillTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.source = self.root / "source.sqlite3"
        self.target = self.root / "backup.sqlite3"
        self.evidence = self.root / "backup.json"
        self.restored = self.root / "restored.sqlite3"
        self.store = Store(self.source, namespace="tenant-a", workspace="work-a")
        self.store.remember("private fixture marker", "test")
        Store(self.source, namespace="tenant-b", workspace="work-b").remember(
            "another private fixture marker", "test")
        content = b"document revision one"
        self.store.doc_sync("MEMORY.md", base64.b64encode(content).decode(),
                            hashlib.sha256(content).hexdigest(), 0)
        with closing(sqlite3.connect(self.source)) as db:
            self.identity = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]

    def backup(self, **kwargs):
        return recovery.backup(self.source, self.target, self.evidence,
                               expected_database_id=self.identity, **kwargs)

    def drill(self, **kwargs):
        return recovery.restore_drill(self.target, self.restored, self.evidence,
                                      expected_database_id=self.identity, **kwargs)

    def no_artifacts(self):
        for path in (self.target, self.evidence, self.restored):
            self.assertFalse(os.path.lexists(path))
        self.assertEqual(list(self.root.glob(".recovery-*")), [])

    def test_backup_and_drill_compare_all_scopes_revisions_and_identity(self):
        report = self.backup()
        restored = self.drill()
        self.assertEqual(restored["status"], "verified")
        self.assertEqual(report["snapshot"], restored["snapshot"])
        scopes = report["snapshot"]["scoped_counts"]["memories"]
        self.assertTrue(any(row[:2] == ["tenant-a", "work-a"] for row in scopes))
        self.assertTrue(any(row[:2] == ["tenant-b", "work-b"] for row in scopes))
        self.assertEqual(report["snapshot"]["document_revisions"][0]["revision"], 1)
        self.assertEqual(report["database_id"], self.identity)
        for path in (self.target, self.evidence, self.restored):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private fixture marker", json.dumps(restored))
        self.assertNotIn("private-document", json.dumps(restored))
        with closing(sqlite3.connect(self.source)) as source, closing(sqlite3.connect(self.restored)) as target:
            self.assertEqual(source.execute("SELECT COUNT(*) FROM backup_metadata").fetchone()[0], 0)
            self.assertEqual(source.execute("SELECT * FROM memories ORDER BY id").fetchall(),
                             target.execute("SELECT * FROM memories ORDER BY id").fetchall())
        self.assertEqual(list(self.root.glob(".recovery-*")), [])

    def test_publication_cleanup_continues_after_directory_sync_failure(self):
        sync_calls = []

        def sync_directory(path):
            sync_calls.append(path)
            if len(sync_calls) == 2:
                raise OSError("publication sync failed")
            if len(sync_calls) == 3:
                raise OSError("cleanup sync failed")

        with patch.object(recovery, "_sync_directory", side_effect=sync_directory):
            with self.assertRaisesRegex(OSError, "publication sync failed"):
                self.backup()
        self.no_artifacts()
        self.assertTrue(self.source.is_file())

    def test_online_backup_includes_committed_uncheckpointed_wal_not_uncommitted_rows(self):
        with closing(sqlite3.connect(self.source)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE documents SET revision=7")
            writer.commit()
            self.assertGreater(Path(str(self.source) + "-wal").stat().st_size, 0)
            writer.execute("UPDATE documents SET revision=8")  # uncommitted
            report = self.backup()
            self.assertEqual(report["source_journal_mode"], "wal")
            self.assertEqual(report["snapshot"]["document_revisions"][0]["revision"], 7)
            writer.rollback()
        self.drill()
        for path in (self.target, self.restored):
            for suffix in recovery.SIDECARS:
                self.assertFalse(Path(str(path) + suffix).exists())

    def test_snapshot_comparison_does_not_race_later_live_writes(self):
        with closing(sqlite3.connect(self.source)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        original = recovery._copy

        def copy_after_writer_commit(src, destination, check):
            with closing(sqlite3.connect(self.source)) as writer:
                writer.execute("UPDATE documents SET revision=99")
                writer.commit()
            return original(src, destination, check)

        with patch.object(recovery, "_copy", side_effect=copy_after_writer_commit):
            report = self.backup()
        self.assertEqual(report["snapshot"]["document_revisions"][0]["revision"], 1)
        with closing(sqlite3.connect(self.source)) as source:
            self.assertEqual(source.execute("SELECT revision FROM documents").fetchone()[0], 99)
        self.drill()

    def test_wrong_expected_identity_rejected_without_outputs(self):
        with self.assertRaisesRegex(ValueError, "identity"):
            recovery.backup(self.source, self.target, self.evidence, expected_database_id="wrong")
        self.no_artifacts()

    def test_arbitrary_sqlite_and_missing_source_are_rejected(self):
        arbitrary = self.root / "arbitrary.sqlite3"
        with closing(sqlite3.connect(arbitrary)) as db:
            db.execute("CREATE TABLE unrelated(value)")
        with self.assertRaises(sqlite3.Error):
            recovery.backup(arbitrary, self.target, self.evidence, expected_database_id=self.identity)
        with self.assertRaises(FileNotFoundError):
            recovery.backup(self.root / "missing", self.target, self.evidence, expected_database_id=self.identity)
        self.no_artifacts()

    def test_corrupt_source_is_rejected(self):
        self.source.write_bytes(b"not sqlite")
        with self.assertRaises(sqlite3.DatabaseError):
            self.backup()
        self.no_artifacts()

    def test_existing_and_dangling_symlink_outputs_never_overwritten(self):
        for existing in (self.target, self.evidence, self.restored):
            existing.write_bytes(b"keep existing")
        with self.assertRaises(FileExistsError):
            self.backup()
        self.assertEqual(self.target.read_bytes(), b"keep existing")
        self.target.unlink()
        self.target.symlink_to(self.root / "missing")
        with self.assertRaises(FileExistsError):
            self.backup()
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(self.evidence.read_bytes(), b"keep existing")
        self.assertEqual(self.restored.read_bytes(), b"keep existing")

    def test_restore_rejects_existing_target_and_source_alias(self):
        self.backup()
        self.restored.write_bytes(b"keep existing")
        with self.assertRaises(FileExistsError):
            self.drill()
        self.assertEqual(self.restored.read_bytes(), b"keep existing")
        with self.assertRaises(ValueError):
            recovery.restore_drill(self.target, self.target, self.evidence,
                                   expected_database_id=self.identity)
        with self.assertRaises(ValueError):
            recovery.backup(self.source, self.source, self.evidence,
                            expected_database_id=self.identity)

    def test_orphan_output_sidecars_never_consumed_or_deleted(self):
        for suffix in recovery.SIDECARS:
            sidecar = Path(str(self.target) + suffix)
            sidecar.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                self.backup()
            self.assertEqual(sidecar.read_bytes(), b"keep")
            sidecar.unlink()
        self.no_artifacts()

    def test_private_output_directory_required_without_chmod_existing_directory(self):
        parent = self.root / "shared"
        parent.mkdir(mode=0o755)
        parent.chmod(0o755)
        with self.assertRaises(PermissionError):
            recovery.backup(self.source, parent / "backup", self.evidence,
                            expected_database_id=self.identity)
        self.assertEqual(parent.stat().st_mode & 0o777, 0o755)
        self.no_artifacts()

    def test_tampered_evidence_revisions_and_scoped_counts_fail_closed(self):
        report = self.backup()
        for field in ("scoped_counts", "document_revisions"):
            altered = json.loads(json.dumps(report))
            altered["snapshot"][field] = []
            self.evidence.write_text(json.dumps(altered))
            with self.assertRaisesRegex(ValueError, "evidence"):
                self.drill()
            self.assertFalse(self.restored.exists())
        self.evidence.write_text(json.dumps(report))
        self.drill()

    def test_modified_backup_fails_even_when_counts_and_revisions_unchanged(self):
        self.backup()
        with closing(sqlite3.connect(self.target)) as db:
            db.execute("UPDATE memories SET content='tampered'")
            db.commit()
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.drill()
        self.assertFalse(self.restored.exists())

    def test_corrupt_backup_and_wrong_manifest_identity_rejected(self):
        report = self.backup()
        report["database_id"] = "wrong"
        self.evidence.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "identity"):
            self.drill()
        report["database_id"] = self.identity
        self.evidence.write_text(json.dumps(report))
        self.target.write_bytes(b"not sqlite")
        with self.assertRaises(sqlite3.DatabaseError):
            self.drill()
        self.assertFalse(self.restored.exists())

    def test_backup_sidecars_rejected_during_restore(self):
        self.backup()
        sidecar = Path(str(self.target) + "-wal")
        sidecar.write_bytes(b"keep")
        with self.assertRaisesRegex(ValueError, "sidecars"):
            self.drill()
        self.assertEqual(sidecar.read_bytes(), b"keep")
        self.assertFalse(self.restored.exists())

    def test_copy_failure_and_keyboard_interrupt_remove_only_staging(self):
        for error in (sqlite3.OperationalError("disk full"), KeyboardInterrupt()):
            with patch.object(recovery, "_copy", side_effect=error):
                with self.assertRaises(type(error)):
                    self.backup()
            self.no_artifacts()

    def test_publication_race_preserves_new_existing_target(self):
        original = recovery._publish

        def race(pairs):
            self.target.write_bytes(b"concurrent file")
            return original(pairs)

        with patch.object(recovery, "_publish", side_effect=race):
            with self.assertRaises(FileExistsError):
                self.backup()
        self.assertEqual(self.target.read_bytes(), b"concurrent file")
        self.assertFalse(self.evidence.exists())
        self.assertEqual(list(self.root.glob(".recovery-*")), [])

    def test_evidence_publication_failure_rolls_back_owned_backup_only(self):
        original = os.link

        def fail_evidence(source, destination):
            if destination == self.evidence:
                self.evidence.write_bytes(b"concurrent evidence")
                raise FileExistsError(str(destination))
            return original(source, destination)

        with patch.object(recovery.os, "link", side_effect=fail_evidence):
            with self.assertRaises(FileExistsError):
                self.backup()
        self.assertFalse(self.target.exists())
        self.assertEqual(self.evidence.read_bytes(), b"concurrent evidence")

    def test_copy_inventory_mismatch_never_publishes_restore(self):
        self.backup()
        original = recovery._inventory
        calls = []

        def mismatch(db, identity):
            result = original(db, identity)
            calls.append(1)
            if len(calls) == 2:
                result["document_revisions"] = []
            return result

        with patch.object(recovery, "_inventory", side_effect=mismatch):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                self.drill()
        self.assertFalse(self.restored.exists())

    def test_timeout_and_invalid_timeouts_leave_no_outputs(self):
        for timeout in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.backup(timeout=timeout)
        with self.assertRaises((TimeoutError, sqlite3.OperationalError)):
            self.backup(timeout=1e-12)
        self.no_artifacts()

    def test_uri_metacharacters_do_not_select_another_database(self):
        unusual = self.root / "source #?% ü.sqlite3"
        self.source.rename(unusual)
        report = recovery.backup(unusual, self.target, self.evidence,
                                 expected_database_id=self.identity)
        self.assertEqual(report["database_id"], self.identity)
        self.drill()

    def test_cli_success_and_safe_failure_exit_status(self):
        command = [sys.executable, "-m", "palimpsest.recovery_drill", "backup",
                   str(self.source), str(self.target), "--evidence", str(self.evidence),
                   "--expected-database-id", self.identity]
        process = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(json.loads(process.stdout)["status"], "verified")
        process = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(process.returncode, 1)
        self.assertEqual(json.loads(process.stdout)["error"], "FileExistsError")
        output = io.StringIO()
        with redirect_stdout(output):
            code = recovery.main(["restore-drill", str(self.target), str(self.restored),
                                  "--evidence", str(self.evidence),
                                  "--expected-database-id", self.identity])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "verified")


    def test_database_and_evidence_sidecar_aliases_are_rejected(self):
        for suffix in recovery.SIDECARS:
            with self.assertRaisesRegex(ValueError, "sidecars"):
                recovery.backup(self.source, Path(str(self.source) + suffix), self.evidence,
                                expected_database_id=self.identity)
            with self.assertRaisesRegex(ValueError, "sidecars"):
                recovery.backup(self.source, self.target, Path(str(self.target) + suffix),
                                expected_database_id=self.identity)
        self.no_artifacts()
        self.backup()
        with self.assertRaisesRegex(ValueError, "sidecars"):
            recovery.restore_drill(self.target, Path(str(self.target) + "-wal"), self.evidence,
                                   expected_database_id=self.identity)

    def test_malformed_manifest_returns_safe_cli_failure(self):
        self.backup()
        for payload in ("[]", "null", "{broken", "{}"):
            self.evidence.write_text(payload)
            output = io.StringIO()
            with redirect_stdout(output):
                code = recovery.main(["restore-drill", str(self.target), str(self.restored),
                                      "--evidence", str(self.evidence),
                                      "--expected-database-id", self.identity])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(output.getvalue())["status"], "error")
            self.assertFalse(self.restored.exists())

    def test_symlink_source_manifest_and_output_directory_rejected(self):
        alias = self.root / "source-alias"
        alias.symlink_to(self.source)
        with self.assertRaises(ValueError):
            recovery.backup(alias, self.target, self.evidence, expected_database_id=self.identity)
        parent_alias = self.root / "directory-alias"
        parent_alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(PermissionError):
            recovery.backup(self.source, parent_alias / "backup", self.evidence,
                            expected_database_id=self.identity)
        self.no_artifacts()
        self.backup()
        evidence_alias = self.root / "evidence-alias"
        evidence_alias.symlink_to(self.evidence)
        with self.assertRaises(ValueError):
            recovery.restore_drill(self.target, self.restored, evidence_alias,
                                   expected_database_id=self.identity)

    def test_read_only_source_and_backup_bytes_and_modes_remain_unchanged(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
        self.source.chmod(0o400)
        original = self.source.read_bytes()
        self.backup()
        backup_bytes, evidence_bytes = self.target.read_bytes(), self.evidence.read_bytes()
        self.target.chmod(0o400)
        self.drill()
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.source.stat().st_mode & 0o777, 0o400)
        self.assertEqual(self.target.read_bytes(), backup_bytes)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o400)
        self.assertEqual(self.evidence.read_bytes(), evidence_bytes)

    def test_partial_copy_disk_error_cleans_staging(self):
        def partial_copy(source, destination, check):
            destination.write_bytes(b"partial database")
            raise OSError("simulated ENOSPC")

        with patch.object(recovery, "_copy", side_effect=partial_copy):
            with self.assertRaises(OSError):
                self.backup()
        self.no_artifacts()

    def test_backup_snapshot_mismatch_never_publishes(self):
        original = recovery._inventory
        calls = []

        def mismatch(db, identity):
            report = original(db, identity)
            calls.append(1)
            if len(calls) == 2:
                report["scoped_counts"] = {}
            return report

        with patch.object(recovery, "_inventory", side_effect=mismatch):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                self.backup()
        self.no_artifacts()


    def test_exclusive_source_lock_fails_without_outputs(self):
        with closing(sqlite3.connect(self.source)) as locker:
            locker.execute("PRAGMA journal_mode=DELETE")
            locker.execute("BEGIN EXCLUSIVE")
            with self.assertRaises((sqlite3.OperationalError, TimeoutError)):
                self.backup(timeout=0.1)
            locker.rollback()
        self.no_artifacts()

    def test_corrupted_copy_never_published(self):
        original = recovery._copy

        def corrupt(source, destination, check):
            original(source, destination, check)
            destination.write_bytes(b"corrupted after copy")

        with patch.object(recovery, "_copy", side_effect=corrupt):
            with self.assertRaises(sqlite3.DatabaseError):
                self.backup()
        self.no_artifacts()

    def test_restore_copy_failure_keeps_backup_and_evidence_unchanged(self):
        self.backup()
        artifact, evidence = self.target.read_bytes(), self.evidence.read_bytes()
        with patch.object(recovery, "_copy", side_effect=OSError("simulated ENOSPC")):
            with self.assertRaises(OSError):
                self.drill()
        self.assertFalse(self.restored.exists())
        self.assertEqual(self.target.read_bytes(), artifact)
        self.assertEqual(self.evidence.read_bytes(), evidence)
        self.assertEqual(list(self.root.glob(".recovery-*")), [])


if __name__ == "__main__":
    unittest.main()
