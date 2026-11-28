import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ReleaseContractTests(unittest.TestCase):
    def run_checker(self):
        return subprocess.run(
            [sys.executable, "scripts/check_release_contract.py"],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )

    def test_release_contract_checker_passes(self):
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_workflow_has_tag_only_trigger(self):
        workflow = (ROOT / ".github/workflows/release-gates.yml").read_text()
        trigger = workflow.split("jobs:", 1)[0]
        self.assertIn("push:", trigger)
        self.assertIn("tags:", trigger)
        self.assertNotIn("pull_request", trigger)
        self.assertNotIn("schedule:", trigger)
        self.assertNotIn("workflow_dispatch", trigger)
        self.assertNotIn("branches:", trigger)

    def test_tag_gate_exposes_the_pinned_release_venv_linter(self):
        text = (ROOT / ".github/workflows/release-gates.yml").read_text()
        self.assertIn("RUFF_BIN: ${{ github.workspace }}/.venv-release/bin/ruff", text)
        self.assertIn(".venv-release/bin/ruff --version", text)
        self.assertLess(text.index(".venv-release/bin/ruff --version"),
                        text.index("Run the full test suite"))
