"""Read-only historical BSC binding inspection through the operator CLI."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from palimpsest.bsc_source_binding import DDL
from palimpsest.store import Store


class BindingInspectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        with self.store._connection() as db:
            self.database_id = db.execute(
                "SELECT value FROM schema_meta WHERE key='database_id'"
            ).fetchone()[0]

    def binding(self, ident="orphan-a", database_id=None, namespace=None):
        with self.store._connection(write=True) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='bsc_source_bindings_v1'"
            ).fetchone():
                db.execute(DDL)
            db.execute(
                "INSERT INTO bsc_source_bindings_v1 VALUES(?,?,?,?,?,?)",
                (ident, database_id or self.database_id,
                 namespace or self.store.namespace, self.store.workspace,
                 "source-sensitive", "a" * 64),
            )

    def cli(self, *extra):
        return subprocess.run(
            [sys.executable, "scripts/inspect_bsc_bindings.py", "--database",
             str(self.path), "--expected-database-id", self.database_id,
             "--namespace", self.store.namespace, "--workspace", self.store.workspace,
             *extra],
            env=dict(os.environ, PYTHONPATH="."), capture_output=True, text=True,
            timeout=20,
        )

    def digest(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_operator_inspects_orphans_without_modifying_database(self):
        self.binding()
        before = self.digest()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["rows"], [
            {"projection_id": "orphan-a", "classification": "orphan"}
        ])
        self.assertEqual(report["counts"], {"orphan": 1, "retained": 0, "ambiguous": 0})
        self.assertTrue(report["read_only"])
        self.assertFalse(report["deletion_authorized"])
        self.assertEqual(report["database_id"], self.database_id)
        self.assertEqual(self.digest(), before)
        self.assertNotIn("source-sensitive", result.stdout)
        self.assertNotIn("a" * 64, result.stdout)

    def test_absent_table_is_not_empty_or_created(self):
        before = self.digest()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["binding_table"], "absent")
        self.assertEqual(report["rows"], [])
        self.assertTrue(report["exhaustive"])
        self.assertFalse(report["has_more"])
        self.assertIsNone(report["next_after"])
        self.assertEqual(self.digest(), before)

    def test_owned_retained_and_ambiguous_rows_are_not_cleanup_authority(self):
        source = self.store.remember("Cedar review approve", "fixture")
        row = self.store.bsc_put_sequence(
            ["review", "approve"], memory_id=source["id"], dimensions=256
        )
        self.binding("foreign-database", database_id="not-this-database")
        standalone = self.store.bsc_put_sequence(["review"], dimensions=256)
        self.binding(standalone["id"])
        other = Store(self.path, namespace="other", workspace=self.store.workspace)
        foreign = other.bsc_put_sequence(["review"], dimensions=256)
        self.binding(foreign["id"])
        self.binding("hidden-other-scope", namespace="other")
        before = self.digest()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        states = {r["projection_id"]: r["classification"] for r in report["rows"]}
        self.assertEqual(states, {row["id"]: "retained", standalone["id"]: "ambiguous",
                                  foreign["id"]: "ambiguous", "foreign-database": "ambiguous"})
        self.assertEqual(report["counts"], {"orphan": 0, "retained": 1, "ambiguous": 3})
        self.assertFalse(report["deletion_authorized"])
        self.assertEqual(self.digest(), before)
        self.assertNotIn("hidden-other-scope", result.stdout)
        self.assertNotIn("not-this-database", result.stdout)

    def test_keyset_pages_are_sorted_disjoint_and_truthfully_bounded(self):
        for ident in ("row-c", "row-a", "row-b"):
            self.binding(ident)
        first = self.cli("--limit", "2")
        self.assertEqual(first.returncode, 0, first.stderr)
        page = json.loads(first.stdout)
        self.assertEqual([r["projection_id"] for r in page["rows"]], ["row-a", "row-b"])
        self.assertEqual(page["counts"]["orphan"], 2)
        self.assertEqual(page["count_scope"], "returned_page")
        self.assertTrue(page["has_more"])
        self.assertFalse(page["exhaustive"])
        second = self.cli("--limit", "2", "--after", page["next_after"])
        self.assertEqual(second.returncode, 0, second.stderr)
        page2 = json.loads(second.stdout)
        self.assertEqual(page2["rows"], [{"projection_id": "row-c", "classification": "orphan"}])
        self.assertFalse(page2["has_more"])
        self.assertFalse(page2["exhaustive"])
        self.assertIsNone(page2["next_after"])
        empty = json.loads(self.cli("--after", "row-z").stdout)
        self.assertEqual(empty["rows"], [])
        self.assertEqual(sum(empty["counts"].values()), 0)
        self.assertFalse(empty["exhaustive"])

    def test_identity_mismatch_refuses_without_echo_or_mutation(self):
        self.binding()
        before = self.digest()
        result = self.cli("--expected-database-id", "synthetic-private-identity")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "BSC binding inspection refused: invalid identity, schema or input.\n")
        self.assertEqual(self.digest(), before)

    def test_missing_database_is_not_created(self):
        missing = self.path.parent / "missing.db"
        result = self.cli("--database", str(missing))
        self.assertEqual(result.returncode, 2)
        self.assertFalse(missing.exists())

    def test_incompatible_binding_schema_refuses_unchanged(self):
        with self.store._connection(write=True) as db:
            db.execute("CREATE TABLE bsc_source_bindings_v1 (sensitive TEXT)")
        before = self.digest()
        result = self.cli()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("sensitive", result.stderr)
        self.assertEqual(self.digest(), before)

    def test_core_schema_tampering_is_not_treated_as_empty_inventory(self):
        with self.store._connection(write=True) as db:
            db.execute("DROP TABLE bsc_projections")
        before = self.digest()
        result = self.cli()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.digest(), before)

    def test_invalid_page_bounds_and_apply_flag_refuse_unchanged(self):
        self.binding()
        before = self.digest()
        for args in (("--limit", "0"), ("--limit", "501"), ("--after", ""), ("--apply",)):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.digest(), before)

    def test_direct_inspector_requires_read_only_store_and_typed_limits(self):
        from palimpsest.bsc_binding_inspection import inspect_bindings

        with self.assertRaisesRegex(ValueError, "read-only Store required"):
            inspect_bindings(self.store, self.database_id)
        readonly = Store(self.path, read_only=True, initialize=False)
        for limit in (True, 0, 501, 1.5, "2"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                inspect_bindings(readonly, self.database_id, limit=limit)
        for identity in (None, "", "x" * 129):
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                inspect_bindings(readonly, identity)
        for cursor in (1, "", "x" * 513):
            with self.subTest(cursor=cursor), self.assertRaises(ValueError):
                inspect_bindings(readonly, self.database_id, after=cursor)

    def test_parallel_inspections_resolve_every_future_without_writes(self):
        self.binding()
        before = self.digest()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.cli) for _ in range(4)]
            reports = []
            for future in futures:
                result = future.result(timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                reports.append(json.loads(result.stdout))
        self.assertEqual(len(reports), 4)
        self.assertTrue(all(report == reports[0] for report in reports))
        self.assertEqual(self.digest(), before)

    def test_each_page_is_fresh_not_a_cross_request_snapshot(self):
        self.binding("row-a")
        before = json.loads(self.cli("--limit", "1").stdout)
        self.assertFalse(before["has_more"])
        self.binding("row-b")
        after = json.loads(self.cli("--limit", "1").stdout)
        self.assertTrue(after["has_more"])
        self.assertEqual(after["rows"], before["rows"])

    def test_one_page_uses_one_pinned_snapshot_then_next_call_observes_commit(self):
        import sqlite3
        from contextlib import closing
        from unittest.mock import patch

        from palimpsest.bsc_binding_inspection import inspect_bindings
        from palimpsest.bsc_source_binding import _present

        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        source = self.store.remember("Cedar review approve", "fixture")
        row = self.store.bsc_put_sequence(["review"], memory_id=source["id"], dimensions=256)
        readonly = Store(self.path, read_only=True, initialize=False)
        commits = []

        def commit_after_binding_admission(db):
            present = _present(db)
            with self.store._connection(write=True) as writer:
                writer.execute("DELETE FROM bsc_projections WHERE id=?", (row["id"],))
            commits.append(True)
            return present

        with patch("palimpsest.bsc_binding_inspection._present", commit_after_binding_admission):
            first = inspect_bindings(readonly, self.database_id)
        self.assertEqual(commits, [True])
        self.assertEqual(first["rows"], [{"projection_id": row["id"], "classification": "retained"}])
        next_page = inspect_bindings(readonly, self.database_id)
        self.assertEqual(next_page["rows"], [{"projection_id": row["id"], "classification": "orphan"}])
