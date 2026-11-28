"""Read-only current-state comparison is not restore/promotion authority."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from palimpsest import recovery_drill
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class RecoveryCurrentStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source.db"
        self.backup = self.root / "backup.db"
        self.evidence = self.root / "backup.json"
        self.store = Store(self.source)
        self.identity = self.store.health()["database_identity"]
        self.fact = remember_verified(self.store, "Synthetic Cedar owner Mira", "fixture")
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

    def test_real_forget_after_backup_blocks_comparison_without_writes(self):
        before = (self.backup.read_bytes(), self.source.read_bytes(), self.evidence.read_bytes())
        positive = self.cli()
        self.assertEqual(positive.returncode, 0, positive.stderr)
        original = json.loads(positive.stdout)
        self.assertEqual(original["status"], "unchanged")
        self.assertFalse(original["promotion_authorized"])
        self.assertEqual(before, (self.backup.read_bytes(), self.source.read_bytes(), self.evidence.read_bytes()))
        self.store.forget(self.fact["id"])
        after = self.source.read_bytes()
        blocked = self.cli()
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        report = json.loads(blocked.stdout)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["counts"]["newly_deleted"], 1)
        self.assertFalse(report["promotion_authorized"])
        self.assertEqual(after, self.source.read_bytes())
        for private in (self.fact["id"], "Cedar", "Mira", "fixture"):
            self.assertNotIn(private, blocked.stdout)

    def compare(self, **overrides):
        from palimpsest.recovery_current_state import compare_current_state
        args = dict(expected_database_id=self.identity, namespace=self.store.namespace,
                    workspace=self.store.workspace)
        args.update(overrides)
        return compare_current_state(self.backup, self.evidence, self.source, **args)

    def test_manifest_readback_never_uses_unbounded_read(self):
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded manifest read")):
            self.assertEqual(self.compare()["status"], "unchanged")

    def test_wrong_identity_refused(self):
        result = self.cli("--expected-database-id", "wrong")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["error"], "recovery_comparison_refused")

    def test_unknown_scope_refused_without_creation(self):
        result = self.cli("--workspace", "unknown")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Cedar", result.stdout + result.stderr)

    def test_absent_current_is_not_created(self):
        absent = self.root / "absent.db"
        self.assertEqual(self.cli("--current", str(absent)).returncode, 1)
        self.assertFalse(absent.exists())

    def test_unrelated_database_identity_refused(self):
        other = self.root / "other.db"
        Store(other)
        self.assertEqual(self.cli("--current", str(other)).returncode, 1)

    def test_backup_substitution_refused(self):
        with self.backup.open("ab") as stream:
            stream.write(b"substitution")
        self.assertEqual(self.cli().returncode, 1)

    def test_old_manifest_refused(self):
        evidence = json.loads(self.evidence.read_text())
        evidence["version"] = "palimpsest-recovery-v3"
        self.evidence.write_text(json.dumps(evidence))
        self.assertEqual(self.cli().returncode, 1)

    def test_row_bound_refuses_instead_of_certifying_partial_comparison(self):
        remember_verified(self.store, "Additional record", "fixture")
        self.assertEqual(self.cli("--max-rows", "1").returncode, 1)

    def test_same_count_content_drift_blocks(self):
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET content=? WHERE id=?", ("Changed value", self.fact["id"]))
        report = self.compare()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["counts"]["changed"], 1)
        self.assertEqual(report["counts"]["missing"], 0)

    def test_foreign_scope_changes_do_not_leak_or_block(self):
        other = Store(self.source, namespace="foreign", workspace="other")
        fact = remember_verified(other, "Foreign sensitive content", "fixture")
        other.forget(fact["id"])
        self.assertEqual(self.compare()["status"], "unchanged")

    def test_missing_memory_blocks_without_claiming_deletion_proof(self):
        with self.store._connection(write=True) as db:
            db.execute("DELETE FROM memories WHERE id=?", (self.fact["id"],))
        report = self.compare()
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["counts"]["missing"], 1)
        self.assertFalse(report["complete_deletion_history_proven"])

    def test_retained_history_regression_refuses(self):
        self.store.forget(self.fact["id"])
        self.backup.unlink()
        self.evidence.unlink()
        recovery_drill.backup(self.source, self.backup, self.evidence,
                              expected_database_id=self.identity)
        with self.store._connection(write=True) as db:
            trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='forget_events_no_delete'").fetchone()[0]
            db.execute("DROP TRIGGER forget_events_no_delete")
            db.execute("DELETE FROM forget_events")
            db.execute(trigger)
        self.assertEqual(self.cli().returncode, 1)

    def test_pinned_current_snapshot_and_next_comparison_observes_late_forget(self):
        from palimpsest import recovery_current_state as comparison
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        original = comparison._rows
        fired = []

        def late(db, table, *args):
            result = original(db, table, *args)
            if table == "memories" and len(fired) == 1:
                fired.append(True)
                self.store.forget(self.fact["id"])
            elif table == "memories" and not fired:
                fired.append(True)
            return result

        with patch.object(comparison, "_rows", side_effect=late):
            self.assertEqual(self.compare()["status"], "unchanged")
        self.assertEqual(len(fired), 2)
        self.assertEqual(self.compare()["counts"]["newly_deleted"], 1)

    def test_symlink_and_alias_inputs_refuse(self):
        linked = self.root / "linked.db"
        linked.symlink_to(self.source)
        self.assertEqual(self.cli("--current", str(linked)).returncode, 1)
        self.assertEqual(self.cli("--current", str(self.backup)).returncode, 1)

    def test_schema_tampering_refused(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("DROP TABLE forget_events")
            db.commit()
        self.assertEqual(self.cli().returncode, 1)

    def test_deadline_refuses_with_fixed_diagnostic(self):
        result = self.cli("--timeout", "0.000001")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["error"], "recovery_comparison_refused")
