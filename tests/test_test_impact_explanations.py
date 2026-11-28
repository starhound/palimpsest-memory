"""Public change-analysis suggestions carry inspectable static support, not coverage."""

import json
import subprocess
import sys
import unittest

from tests import test_coding_tools


class TestImpactExplanations(unittest.TestCase):
    setUp = test_coding_tools.CodingToolsTests.setUp

    def test_change_analysis_cites_resolved_test_edge(self):
        (self.repo / "app.py").write_text("def greet(name):\n    return name.upper()\n")
        out = self.svc.dispatch("code_change_analysis", {"repository": str(self.repo)})
        item = next(
            x for x in out["suggested_tests"] if x["file_path"] == "test_app.py"
        )
        self.assertFalse(item["coverage_measured"])
        proof = next(
            x for x in item["support"] if x["basis"] == "resolved_indexed_edge"
        )
        self.assertEqual(proof["file_path"], "test_app.py")
        self.assertEqual(proof["target_symbol"], "greet")
        self.assertEqual(proof["edge_target"], "app.greet")
        self.assertEqual(proof["edge_kind"], "test")
        self.assertGreaterEqual(proof["line"], 1)
        self.assertEqual(len(proof["content_hash"]), 64)
        self.assertEqual(proof["indexed_revision"], out["head_revision"])

    def test_stale_filename_match_is_not_suggested(self):
        (self.repo / "test_app.py").write_text("def replacement(): pass\n")
        (self.repo / "app.py").write_text("def greet(name): return name.upper()\n")
        out = self.svc.dispatch("code_change_analysis", {"repository": str(self.repo)})
        self.assertFalse(
            any(x["file_path"] == "test_app.py" for x in out["suggested_tests"])
        )

    def test_ambiguous_symbol_has_no_static_test_support(self):
        (self.repo / "other.py").write_text("def greet(name): return name\n")
        (self.repo / "test_app.py").write_text(
            'def test_unknown(): return greet("x")\n'
        )
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "ambiguous fixture",
            ],
            check=True,
        )
        self.svc.dispatch("code_refresh", {"repository": str(self.repo)})
        (self.repo / "app.py").write_text("def greet(name): return name.upper()\n")
        out = self.svc.dispatch("code_change_analysis", {"repository": str(self.repo)})
        suggestions = [
            x for x in out["suggested_tests"] if x["file_path"] == "test_app.py"
        ]
        self.assertTrue(
            suggestions
        )  # Honest filename support survives, not static ownership.
        self.assertTrue(
            all(
                p["basis"] == "filename_relationship"
                for x in suggestions
                for p in x["support"]
            )
        )
        self.assertTrue(
            all(len(p["content_hash"]) == 64 for x in suggestions for p in x["support"])
        )

    def test_no_changes_have_no_suggestions(self):
        out = self.svc.dispatch("code_change_analysis", {"repository": str(self.repo)})
        self.assertEqual(out["suggested_tests"], [])

    def test_actual_cli_carries_support(self):
        (self.repo / "app.py").write_text("def greet(name): return name.upper()\n")
        p = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(self.repo.parent / "index.db"),
                "code_change_analysis",
                str(self.repo),
            ],
            text=True,
            capture_output=True,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertTrue(out["suggested_tests"])
        self.assertTrue(
            all(
                x["support"] and x["coverage_measured"] is False
                for x in out["suggested_tests"]
            )
        )
