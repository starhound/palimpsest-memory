import json
import unittest
from pathlib import Path
from unittest.mock import patch

from benchmarks import bench_mixed_repository as benchmark

ROOT = Path(__file__).resolve().parents[1]


class MixedRepositoryBenchmarkTests(unittest.TestCase):
    def test_scoped_service_and_http_routes_have_no_contamination(self):
        report = benchmark.run()
        self.assertTrue(report["acceptance"]["zero_unauthorized_citations"])
        self.assertTrue(report["acceptance"]["zero_foreign_path_or_content_leakage"])
        self.assertTrue(report["acceptance"]["zero_scope_value_leakage"])
        self.assertTrue(report["acceptance"]["scope_refusals"])
        self.assertTrue(report["acceptance"]["expected_symbol_and_note_returned"])
        self.assertTrue(report["acceptance"]["conflicting_notes_absent"])
        self.assertFalse(report["acceptance"]["cross_repository_unscoped_ambiguity_supported"])
        self.assertTrue(report["acceptance"]["measured_supported_symbol_ambiguity"])
        for route in (report["service"], report["authenticated_http"]):
            for alias in ("alpha", "beta"):
                result = route[alias]
                self.assertGreater(result["evidence_count"], 0)
                self.assertEqual(result["paths"], [alias])
                self.assertTrue(result["target_answer_seen"])
                self.assertTrue(result["target_architecture_note_seen"])
                self.assertFalse(result["foreign_answer_seen"])
                self.assertFalse(result["foreign_architecture_note_seen"])
                self.assertEqual(result["contamination_audit"]["wrong_repo_evidence_items"], 0)
                self.assertEqual(result["contamination_audit"]["foreign_path_mentions"], 0)
                self.assertEqual(result["contamination_audit"]["foreign_content_mentions"], 0)
                self.assertEqual(result["contamination_audit"]["scope_mentions"], 0)

    def test_cross_repository_collision_is_derived_from_scoped_results(self):
        collision = benchmark.run()["cross_repository_scoped_collision"]
        self.assertEqual(collision["status"], "duplicate_across_scoped_results")
        self.assertEqual(collision["matching_repositories"], ["alpha", "beta"])
        self.assertGreaterEqual(len(collision["candidate_definitions"]), 2)
        self.assertTrue(all(item["symbol"] == "Router.handle" for item in collision["candidate_definitions"]))
        self.assertFalse(collision["semantic_success"])
        self.assertIn("not an unscoped API result", collision["boundary"])

    def test_actual_symbol_routes_return_multiple_definitions_as_ambiguity(self):
        report = benchmark.run()["supported_symbol_ambiguity"]
        for alias in ("alpha", "beta"):
            for route in ("service", "authenticated_http"):
                result = report[alias][route]
                candidate_ids = [row["candidate_id"] for row in result["candidate_definitions"]]
                source_paths = {row["file_path"] for row in result["candidate_definitions"]}
                self.assertGreater(len(candidate_ids), 1)
                self.assertEqual(len(candidate_ids), len(set(candidate_ids)))
                self.assertGreater(len(source_paths), 1)
                self.assertEqual(result["candidate_count"], len(candidate_ids))
                self.assertEqual(result["distinct_source_count"], len(source_paths))
                self.assertEqual(result["status"], "ambiguous")
                self.assertFalse(result["semantic_success"])
                self.assertEqual(result["selection"], "none; all matching definitions retained as ambiguous")
                self.assertTrue(all(row["qualified_name"] == "Router.handle" for row in result["candidate_definitions"]))
                self.assertEqual(result["contamination_audit"]["wrong_repo_evidence_items"], 0)
                self.assertEqual(result["contamination_audit"]["foreign_path_mentions"], 0)
                self.assertEqual(result["contamination_audit"]["foreign_content_mentions"], 0)
                self.assertEqual(result["contamination_audit"]["scope_mentions"], 0)

    def test_generator_is_reproducible_with_stable_aliases(self):
        generated = benchmark.run()
        repeated = benchmark.run()
        self.assertEqual(generated, repeated)
        serialized = json.dumps(generated)
        self.assertIn('"repository": "alpha"', serialized)
        self.assertIn('"repository": "beta"', serialized)

    def test_recursive_audit_detects_leakage_in_non_evidence_sections(self):
        selected = Path("/synthetic/repos/alpha")
        foreign = Path("/synthetic/repos/beta")
        injected = {
            "evidence": [{"repository_path": str(selected), "snippet": "alpha-route"}],
            "dependents": [{"repository_path": str(foreign), "file_path": "router.py"}],
            "likely_tests": [{"path": "tests/test_router.py", "summary": "beta-route"}],
            "test_evidence": [{"content": "remote gateway"}],
            "linked_decisions": [{"citation": str(foreign / "ARCHITECTURE.md")}],
            "recent_changes": {"note": "beta-route"},
            "citations": [{"repository_path": str(foreign)}],
            "content": "benchmark-scope-private",
        }
        audit = benchmark._audit_output(
            injected, selected, foreign,
            {"alpha": selected, "beta": foreign},
            ("beta-route", "remote gateway"),
        )
        self.assertEqual(audit["wrong_repo_evidence_items"], 2)
        self.assertGreater(audit["foreign_path_mentions"], 0)
        self.assertGreater(audit["foreign_content_mentions"], 0)
        self.assertGreater(audit["scope_mentions"], 0)
        self.assertEqual(
            audit["audited_nested_sections"],
            ["evidence", "dependents", "likely_tests", "test_evidence",
             "linked_decisions", "recent_changes", "citations", "content", "results"],
        )

    def test_http_scope_override_requires_exact_structured_403(self):
        valid = {"error": {"code": "forbidden", "message": "scope overrides are forbidden"}}
        with patch.object(benchmark, "_raw_http_call", return_value=(403, valid)):
            result = benchmark._expect_http_scope_refusal("http://unused", Path("/repo"))
        self.assertEqual(result, {"http_status": 403, "error_code": "forbidden"})
        for status, payload in (
            (500, {"error": {"code": "internal_error", "message": "failed"}}),
            (200, {"result": {}}),
            (403, {"error": "forbidden"}),
            (403, {"error": {"code": "forbidden", "message": ""}}),
        ):
            with self.subTest(status=status, payload=payload):
                with patch.object(benchmark, "_raw_http_call", return_value=(status, payload)):
                    with self.assertRaises(AssertionError):
                        benchmark._expect_http_scope_refusal("http://unused", Path("/repo"))
        with patch.object(benchmark, "_raw_http_call", side_effect=ConnectionError("disconnected")):
            with self.assertRaises(ConnectionError):
                benchmark._expect_http_scope_refusal("http://unused", Path("/repo"))

if __name__ == "__main__":
    unittest.main()
