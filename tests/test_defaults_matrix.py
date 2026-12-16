import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DefaultsMatrixCoverageTests(unittest.TestCase):
    def test_matrix_coverage_check_passes(self):
        import subprocess
        result = subprocess.run(
            ["python", "scripts/check_defaults_matrix.py"], cwd=ROOT,
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("coverage OK", result.stdout)

    def test_matrix_declares_scope_and_all_required_fields(self):
        text = (ROOT / "docs/020-defaults-matrix.md").read_text()
        for field in ("Default", "Prerequisite", "Override", "Safe fallback", "Acceptance"):
            self.assertIn(field, text)
        self.assertIn("v0.19.0", text)
        self.assertIn("Scope boundary", text)


if __name__ == "__main__":
    unittest.main()
