"""Guard the versioned parser experiment and its rollback assertions."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from evaluation.parser_adversarial import FIXTURE_PATH, _run_case, run_suite

ROOT = Path(__file__).resolve().parents[1]

class ParserAdversarialReportTests(unittest.TestCase):
    def test_synthetic_fixture_registry_matches_fixed_limits(self):
        fixture = json.loads(FIXTURE_PATH.read_text())
        self.assertEqual(fixture["schema_version"], "parser-adversarial-fixtures-v1")
        self.assertEqual(set(fixture["languages"]), {"python", "javascript", "typescript", "java", "go", "rust"})
        self.assertEqual(set(fixture["limits"]), {
            "max_source_bytes", "max_worker_output_rows", "worker_wall_deadline_seconds",
            "worker_cpu_limit_seconds", "max_declaration_count", "nested_depth",
            "python_nested_depth", "malformed_prefix_declarations",
        })
        for language, spec in fixture["languages"].items():
            self.assertEqual(set(spec["fixtures"]), {"nested", "generated", "malformed"}, language)
            self.assertTrue(all(item["version"] for item in spec["fixtures"].values()), language)

    def test_resource_stress_case_never_claims_an_unverified_rollback(self):
        fixture = json.loads(FIXTURE_PATH.read_text())
        config = fixture["languages"]["javascript"]
        if config.get("parser") != "tree-sitter-javascript":
            self.skipTest("JavaScript grammar fixture is not identifiable")
        row = _run_case("javascript", "generated", config)
        if row["status"] in {"parser_refused", "deadline_exceeded", "cpu_limit_exceeded"}:
            self.assertTrue(row["refusal_rollback_verified"])
            self.assertEqual(row["index_equal_after_refusal"], True)
        else:
            self.assertIn(row["status"], {"completed", "worker_exited_nonzero"})
            self.assertIsNone(row["index_equal_after_refusal"])


if __name__ == "__main__":
    unittest.main()
