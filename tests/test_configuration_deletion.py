"""Deleted definitions leave the resolver before first-refresh binding."""
import subprocess
import unittest

from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class ConfigurationDeletionTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_first_public_refresh_recovers_after_competing_file_deletion(self):
        service = Service(self.store)
        (self.root / "first.py").write_text("def shared():\n    return 1\n")
        (self.root / "second.py").write_text("def shared():\n    return 2\nshared()\n")
        (self.root / "unique.py").write_text("def solitary():\n    return 3\n")
        (self.root / "config.json").write_text('{"targets": [".shared", ".solitary"]}')
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)

        def bindings():
            with self.store.read_connection() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT e.target_name,f.path,e.resolution FROM code_edges e "
                    "JOIN code_symbols s ON s.id=e.resolved_symbol_id "
                    "JOIN code_files f ON f.id=s.file_id "
                    "WHERE e.kind='configuration' AND e.target_name IN ('shared','solitary') "
                    "ORDER BY e.target_name,f.path"
                )]

        service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(bindings(), [("solitary", "unique.py", "resolved")])
        with self.store.read_connection() as db:
            removed_id = db.execute("SELECT id FROM code_files WHERE path='second.py'").fetchone()[0]
        (self.root / "second.py").unlink()
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(bindings(), [
            ("shared", "first.py", "resolved"),
            ("solitary", "unique.py", "resolved"),
        ], "first refresh still resolves against the deleted competing definition")
        with self.store.read_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM code_files WHERE id=?", (removed_id,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM code_symbols WHERE file_id=?", (removed_id,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM code_edges WHERE file_id=?", (removed_id,)).fetchone()[0], 0)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM code_edges e LEFT JOIN code_symbols s ON s.id=e.resolved_symbol_id "
                "WHERE e.resolved_symbol_id IS NOT NULL AND s.id IS NULL"
            ).fetchone()[0], 0)

    def test_resolver_failure_rolls_back_removed_snapshot_before_recovery(self):
        from unittest.mock import patch

        service = Service(self.store)
        with self.store.read_connection() as db:
            before = tuple(line for line in db.iterdump() if line.startswith('INSERT INTO "code_'))
        (self.root / "other.py").unlink()
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        with patch.object(type(self.index), "_resolve_edges", side_effect=RuntimeError("fixture resolution failure")):
            with self.assertRaisesRegex(RuntimeError, "fixture resolution failure"):
                service.dispatch("code_refresh", {"repository": str(self.root)})
        with self.store.read_connection() as db:
            # Service records the refusal audit separately; all code snapshot rows roll back.
            self.assertEqual(tuple(line for line in db.iterdump() if line.startswith('INSERT INTO "code_')), before)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        with self.store.read_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM code_files WHERE path='other.py'").fetchone()[0], 0)
