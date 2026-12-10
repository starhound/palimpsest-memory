import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from palimpsest.sqlite_opensearch_migration import (
    MigrationRefused,
    deterministic_id,
    migrate_current_records,
)


class MemoryTarget:
    def __init__(self):
        self.docs = {}
        self.writes = 0

    def verify_destination(self, namespace, workspace):
        return {"cluster_name": "synthetic-test", "index": "migration-test",
                "namespace": namespace, "workspace": workspace}

    def get(self, ident):
        return self.docs.get(ident)

    def count(self):
        return len(self.docs)

    def create(self, ident, source):
        self.writes += 1
        if ident in self.docs:
            raise RuntimeError("already exists")
        self.docs[ident] = dict(source)


def source_db(path, rows=()):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.executemany("INSERT INTO schema_meta VALUES(?,?)", [
        ("schema_version", "2"), ("migration_id", "p2-operations-reliability-1"),
        ("database_id", "source-fixture-1"),
    ])
    db.execute("""CREATE TABLE memories (
        id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
        content TEXT NOT NULL, source TEXT NOT NULL, category TEXT NOT NULL,
        status TEXT NOT NULL, created_at TEXT NOT NULL, parent_id TEXT,
        superseded_by TEXT, t_valid TEXT, t_invalid TEXT, chain_root TEXT,
        memory_type TEXT NOT NULL DEFAULT 'fact', preference_state TEXT
    )""")
    db.executemany("INSERT INTO memories(id,namespace,workspace,content,source,category,status,created_at) VALUES(?,?,?,?,?,?,?,?)", rows)
    db.commit()
    db.close()


class MigrationTests(unittest.TestCase):
    def test_dry_run_validates_scope_and_never_writes_or_creates_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, checkpoint = Path(tmp) / "source.db", Path(tmp) / "checkpoint.json"
            source_db(src, [("m1", "n", "w", "hello", "test", "general", "active", "2026-01-01T00:00:00Z"),
                            ("other", "other-n", "other-w", "historic", "test", "general", "superseded", "2026-01-01T00:00:00Z")])
            target = MemoryTarget()
            result = migrate_current_records(src, target, namespace="n", workspace="w",
                                             checkpoint_path=checkpoint, dry_run=True)
            self.assertEqual(result["planned_count"], 1)
            self.assertEqual(target.writes, 0)
            self.assertFalse(checkpoint.exists())
            self.assertEqual(deterministic_id("source-fixture-1", "n", "w", "m1"),
                             deterministic_id("source-fixture-1", "n", "w", "m1"))

    def test_checkpointed_replay_migrates_and_verifies_current_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, checkpoint = Path(tmp) / "source.db", Path(tmp) / "checkpoint.json"
            rows = [(f"m{i}", "n", "w", f"record {i}", "test", "general", "active", "2026-01-01T00:00:00Z") for i in range(3)]
            source_db(src, rows)
            target = MemoryTarget()
            first = migrate_current_records(src, target, namespace="n", workspace="w",
                                            checkpoint_path=checkpoint, batch_size=1)
            self.assertEqual(first["verified_count"], 3)
            self.assertEqual(first["remote_count"], 3)
            self.assertEqual(target.writes, 3)
            second = migrate_current_records(src, target, namespace="n", workspace="w",
                                             checkpoint_path=checkpoint, batch_size=1)
            self.assertEqual(second["verified_count"], 3)
            self.assertEqual(target.writes, 3)
            saved = json.loads(checkpoint.read_text())
            self.assertEqual(saved["cursor"], 3)

    def test_interrupted_run_resumes_from_last_verified_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, checkpoint = Path(tmp) / "source.db", Path(tmp) / "checkpoint.json"
            rows = [(f"m{i}", "n", "w", f"record {i}", "test", "general", "active", "2026-01-01T00:00:00Z") for i in range(2)]
            source_db(src, rows)
            target = MemoryTarget()
            original_create = target.create
            failed = False

            def fail_once(ident, row):
                nonlocal failed
                if not failed:
                    failed = True
                    raise OSError("synthetic interruption")
                original_create(ident, row)

            target.create = fail_once
            with self.assertRaises(OSError):
                migrate_current_records(src, target, namespace="n", workspace="w",
                                        checkpoint_path=checkpoint, batch_size=1)
            self.assertEqual(json.loads(checkpoint.read_text())["cursor"], 0)
            target.create = original_create
            resumed = migrate_current_records(src, target, namespace="n", workspace="w",
                                              checkpoint_path=checkpoint, batch_size=1)
            self.assertEqual(resumed["verified_count"], 2)

    def test_refuses_unrepresentable_rows_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source.db"
            source_db(src, [("m1", "n", "w", "hello", "test", "general", "superseded", "2026-01-01T00:00:00Z")])
            target = MemoryTarget()
            with self.assertRaises(MigrationRefused):
                migrate_current_records(src, target, namespace="n", workspace="w",
                                       checkpoint_path=Path(tmp) / "checkpoint.json")
            self.assertEqual(target.writes, 0)

    def test_evidence_tables_allow_empty_schema_but_refuse_rows_before_writing(self):
        schemas = {
            "immutable_evidence": "id TEXT PRIMARY KEY, namespace TEXT, workspace TEXT",
            "evidence_memory_links": "evidence_id TEXT, memory_id TEXT, relation TEXT, "
                                     "PRIMARY KEY(evidence_id,memory_id,relation)",
            "evidence_revision_attestations": "evidence_id TEXT, memory_id TEXT, relation TEXT, "
                                              "content_sha256 TEXT, PRIMARY KEY(evidence_id,memory_id,relation)",
        }
        for table, columns in schemas.items():
            with self.subTest(table=table), tempfile.TemporaryDirectory() as tmp:
                src, checkpoint = Path(tmp) / "source.db", Path(tmp) / "checkpoint.json"
                source_db(src, [("m1", "n", "w", "hello", "test", "general", "active", "2026-01-01T00:00:00Z")])
                with sqlite3.connect(src) as db:
                    db.execute(f'CREATE TABLE "{table}" ({columns})')
                target = MemoryTarget()
                result = migrate_current_records(src, target, namespace="n", workspace="w",
                                                 checkpoint_path=checkpoint)
                self.assertEqual(result["verified_count"], 1)
                saved = checkpoint.read_bytes()
                with sqlite3.connect(src) as db:
                    db.execute(f'INSERT INTO "{table}" DEFAULT VALUES')
                fresh = Path(tmp) / "fresh" / "checkpoint.json"
                fresh_target = MemoryTarget()
                for path, destination, dry_run in ((fresh, fresh_target, False),
                                                   (fresh, fresh_target, True),
                                                   (checkpoint, target, False)):
                    with self.subTest(path=path, dry_run=dry_run):
                        with self.assertRaisesRegex(MigrationRefused, "outside current-record migration scope"):
                            migrate_current_records(src, destination, namespace="n", workspace="w",
                                                    checkpoint_path=path, dry_run=dry_run)
                self.assertFalse(fresh.parent.exists())
                self.assertEqual(fresh_target.writes, 0)
                self.assertEqual(checkpoint.read_bytes(), saved)
                self.assertEqual(target.writes, 1)

    def test_refuses_changed_source_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, checkpoint = Path(tmp) / "source.db", Path(tmp) / "checkpoint.json"
            source_db(src, [("m1", "n", "w", "hello", "test", "general", "active", "2026-01-01T00:00:00Z")])
            target = MemoryTarget()
            migrate_current_records(src, target, namespace="n", workspace="w", checkpoint_path=checkpoint)
            with self.assertRaises(MigrationRefused):
                migrate_current_records(src, target, namespace="different", workspace="w", checkpoint_path=checkpoint)


if __name__ == "__main__":
    unittest.main()
