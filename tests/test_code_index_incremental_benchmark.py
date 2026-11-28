"""Accounting contract for the synthetic incremental-index benchmark."""
import unittest

from benchmarks.bench_code_index_incremental import run_case


class IncrementalBenchmarkTests(unittest.TestCase):
    def test_one_file_edit_accounts_work_and_matches_full_reindex(self):
        case = run_case(8)
        incremental = case["incremental"]
        self.assertTrue(case["normalized_source_equal"])
        self.assertEqual(incremental["result"]["files_indexed"], 1)
        self.assertEqual(incremental["parsed_files"], 1)
        self.assertGreaterEqual(incremental["read_calls"], 8)
        self.assertGreater(incremental["read_bytes"], 0)
        self.assertGreater(incremental["sql_statements"], 0)
        self.assertGreaterEqual(incremental["elapsed_seconds"], 0)
        self.assertGreater(case["full_reindex"]["parsed_files"], incremental["parsed_files"])
        noop = case["no_op_control"]
        self.assertEqual(noop["result"]["files_indexed"], 0)
        self.assertEqual(noop["parsed_files"], 0)
        self.assertGreaterEqual(noop["read_calls"], 8)
        self.assertGreaterEqual(noop["read_bytes"], 8 * len("def stable_0():\n    return 0\n"))
        self.assertGreater(noop["sql_statements"], 0)
        self.assertGreaterEqual(noop["elapsed_seconds"], 0)
        invalidation = case["identity_invalidation"]
        self.assertEqual(invalidation["result"]["files_indexed"], 8)
        self.assertEqual(invalidation["parsed_files"], 8)
        self.assertTrue(invalidation["normalized_source_equal"])
        self.assertEqual(invalidation["identity_change"]["policy"], "parser-cache-v1")
        self.assertNotEqual(invalidation["identity_change"]["extractor_version_before"], invalidation["identity_change"]["extractor_version_after"])
        self.assertGreater(invalidation["sql_statements"], 0)
        self.assertGreaterEqual(invalidation["elapsed_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
