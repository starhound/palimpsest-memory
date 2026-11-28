"""Configuration target identity work is snapshot-local, not per source file."""
import subprocess
import unittest
from collections import Counter
from unittest.mock import patch

from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class ConfigurationSnapshotReuseTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_reuses_symbol_identity_across_configuration_files(self):
        service = Service(self.store)
        real_resolve = self.index._resolve_edges
        counts = Counter()

        class Row:
            def __init__(self, row):
                self.row = row
            def __getitem__(self, key):
                if key == "id":
                    counts["symbol_id"] += 1
                return self.row[key]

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

        def refresh():
            counts.clear()
            with patch.object(service.code_index, "_resolve_edges", side_effect=observed):
                service.dispatch("code_refresh", {"repository": str(self.root)})
            return counts["symbol_id"]

        one = refresh()
        for i in range(12):
            (self.root / f"extra{i}.json").write_text('{"target": ".leaf"}')
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        many = refresh()
        self.assertGreater(one, 0)
        self.assertEqual(many, one, "symbol identity recomputed for every configuration file")
        with self.store.read_connection() as db:
            rows = db.execute("SELECT s.qualified_name FROM code_edges e JOIN code_files f ON f.id=e.file_id JOIN code_symbols s ON s.id=e.resolved_symbol_id WHERE e.kind='configuration' AND f.path LIKE 'extra%'").fetchall()
        # The bare leaf key is ambiguous; existing qualified class hints remain.
        self.assertEqual(sorted(row[0] for row in rows), sorted(["First.leaf", "Second.leaf"] * 12))
