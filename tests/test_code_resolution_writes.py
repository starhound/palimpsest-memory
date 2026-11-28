"""Repeat public indexing must not rewrite identical edge bindings."""

import unittest
from unittest.mock import patch

from tests import test_code_resolution_work as fixtures


class ResolutionWriteTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_unchanged_public_index_preserves_edges_without_binding_updates(self):
        def snapshot():
            with self.store.read_connection() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,"
                    "resolution,precision FROM code_edges ORDER BY file_id,line,target_name,kind"
                )]

        before = snapshot()
        statements = []
        original = self.index._resolve_edges

        def observed(db, rid, budget=None):
            db.set_trace_callback(statements.append)
            try:
                return original(db, rid, budget)
            finally:
                db.set_trace_callback(None)

        with patch.object(self.index, "_resolve_edges", side_effect=observed):
            result = self.index.index_repository(str(self.root))
        self.assertEqual(result["files_indexed"], 0)
        self.assertGreater(result["files_skipped"], 0)
        self.assertEqual(snapshot(), before)
        writes = [sql for sql in statements if sql.startswith("UPDATE code_edges SET")]
        self.assertEqual(writes, [], "unchanged bindings must not cause SQL mutations")

    def test_public_repeat_recomputes_changed_binding_metadata(self):
        with self.store.unit_of_work() as db:
            row = db.execute(
                "SELECT id,kind,resolved_symbol_id,resolution,precision FROM code_edges "
                "WHERE kind='test' AND resolution='resolved' LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(row)
            expected = tuple(row)[1:]
            db.execute(
                "UPDATE code_edges SET resolved_symbol_id=NULL,resolution='unresolved',precision=0 "
                "WHERE id=?", (row["id"],)
            )
        self.index.index_repository(str(self.root))
        with self.store.read_connection() as db:
            actual = db.execute(
                "SELECT kind,resolved_symbol_id,resolution,precision FROM code_edges WHERE id=?",
                (row["id"],),
            ).fetchone()
        self.assertEqual(tuple(actual), expected)
