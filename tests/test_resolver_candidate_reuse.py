"""Candidate identity work is local to one admitted resolver snapshot."""
import subprocess
import unittest
from collections import Counter
from unittest.mock import patch

from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class ResolverCandidateReuseTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_deduplicates_same_target_candidates_once(self):
        (self.root / "unique.py").write_text("def singular():\n    return 1\n")
        service = Service(self.store)
        counts = Counter()
        real_resolve = service.code_index._resolve_edges

        class Identity(int):
            def __hash__(self):
                counts[int(self)] += 1
                return super().__hash__()

        class Row:
            def __init__(self, row):
                self.row = row
            def __getitem__(self, key):
                value = self.row[key]
                return Identity(value) if key == "id" else value

        class Cursor:
            def __init__(self, cursor):
                self.cursor = cursor
            def fetchall(self):
                return [Row(row) for row in self.cursor.fetchall()]

        class Connection:
            def __init__(self, db):
                self.db = db
            def execute(self, sql, *args):
                cursor = self.db.execute(sql, *args)
                return Cursor(cursor) if sql.startswith("SELECT s.id,s.name,s.qualified_name") else cursor

        def observed(db, rid, budget=None):
            return real_resolve(Connection(db), rid, budget)

        def refresh(repetitions):
            (self.root / "caller.py").write_text("singular()\n" * repetitions)
            subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
            service.dispatch("code_refresh", {"repository": str(self.root)})
            with self.store.read_connection() as db:
                identity = db.execute("SELECT id FROM code_symbols WHERE name='singular'").fetchone()[0]
                before = [tuple(row) for row in db.execute("SELECT source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,resolution,precision FROM code_edges ORDER BY file_id,line,target_name,kind")]
            counts.clear()
            with patch.object(service.code_index, "_resolve_edges", side_effect=observed):
                service.dispatch("code_refresh", {"repository": str(self.root)})
            with self.store.read_connection() as db:
                after = [tuple(row) for row in db.execute("SELECT source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,resolution,precision FROM code_edges ORDER BY file_id,line,target_name,kind")]
            self.assertEqual(after, before)
            calls = [row for row in after if row[1] == "singular" and row[2] == "call"]
            self.assertEqual(len(calls), repetitions)
            self.assertTrue(all(row[5] == identity and row[6] == "resolved" for row in calls))
            return counts[identity]

        one = refresh(1)
        many = refresh(24)
        self.assertGreater(one, 0)
        self.assertEqual(many, one, "same target candidate identities rehashed per edge")
