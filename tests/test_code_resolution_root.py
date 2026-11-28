"""Resolver source reads share one transaction-local repository identity."""

import unittest
from unittest.mock import patch

from tests import test_code_resolution_work as fixtures


class ResolutionRootTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_repeat_reads_repository_root_once_with_identical_evidence(self):
        def snapshot():
            with self.store.read_connection() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,"
                    "resolution,precision FROM code_edges ORDER BY file_id,line,target_name,kind"
                )]

        before = snapshot()
        self.assertTrue(any(row[2] == "configuration" for row in before))
        statements = []
        original = self.index._resolve_edges

        def observed(db, rid, budget=None):
            db.set_trace_callback(statements.append)
            try:
                return original(db, rid, budget)
            finally:
                db.set_trace_callback(None)

        with patch.object(self.index, "_resolve_edges", side_effect=observed), patch.object(
            self.index, "_read_source", wraps=self.index._read_source
        ) as reads:
            result = self.index.index_repository(str(self.root))
        self.assertEqual(result["files_indexed"], 0)
        self.assertGreater(result["files_skipped"], 0)
        self.assertEqual(snapshot(), before)
        config_reads = [call for call in reads.call_args_list if call.args[1] == "config.json"]
        self.assertTrue(config_reads)
        self.assertTrue(all(str(call.args[0]) == str(self.root) for call in config_reads))
        roots = [sql for sql in statements if sql.startswith("SELECT path FROM code_repositories")]
        self.assertEqual(len(roots), 1, "configuration reads must reuse the admitted root")
