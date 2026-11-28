"""CLI-only deadline overrides stay bounded and report parser coverage honestly."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.index_self import _deadline_seconds

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "index_self.py"
WORKFLOW = ROOT / ".github/workflows/release-gates.yml"


class SelfIndexCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "app.py").write_text("def indexed():\n    return 1\n")
        self.git("init", "-q")
        self.git("add", "app.py")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "baseline",
        )

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def run_cli(self, database, *options):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        env.pop("REMOTE_GPU_EMBEDDING_URL", None)
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--repo",
                str(self.repo),
                "--db",
                str(database),
                "--json",
                *options,
            ],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )

    def test_default_and_explicit_budget_are_receipted_per_invocation(self):
        default = self.run_cli(self.root / "default.sqlite3")
        self.assertEqual(default.returncode, 0, default.stderr)
        default_receipt = json.loads(default.stdout)
        self.assertEqual(default_receipt["ingestion_deadline_seconds"], 60)
        self.assertEqual(default_receipt["parser_outcome_counts"]["declarations"], 1)
        self.assertEqual(default_receipt["files_without_parser_outcome"], 0)
        self.assertEqual(
            sum(default_receipt["parser_outcome_counts"].values()),
            default_receipt["file_count"],
        )

        explicit = self.run_cli(
            self.root / "explicit.sqlite3", "--deadline-seconds", "180"
        )
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        explicit_receipt = json.loads(explicit.stdout)
        self.assertEqual(explicit_receipt["ingestion_deadline_seconds"], 180)
        self.assertEqual(
            explicit_receipt["parser_outcome_counts"]["unsupported_grammar"], 0
        )
        self.assertEqual(explicit_receipt["files_without_parser_outcome"], 0)

    def test_budget_option_rejects_missing_malformed_and_out_of_range_values(self):
        self.assertEqual(_deadline_seconds("1"), 1)
        self.assertEqual(_deadline_seconds("300"), 300)
        for suffix in (
            ("--deadline-seconds",),
            ("--deadline-seconds", "0"),
            ("--deadline-seconds", "301"),
            ("--deadline-seconds", "1.5"),
        ):
            with self.subTest(suffix=suffix):
                database = self.root / ("invalid-" + str(len(suffix)) + ".sqlite3")
                proc = self.run_cli(database, *suffix)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("deadline-seconds", proc.stderr)
                self.assertFalse(database.exists())

    def test_release_gate_selects_180_and_checks_the_receipt(self):
        workflow = WORKFLOW.read_text()
        self.assertIn("scripts/index_self.py --deadline-seconds 180 --json", workflow)
        self.assertIn('result.get("ingestion_deadline_seconds") != 180', workflow)
        self.assertIn('result.get("files_without_parser_outcome")', workflow)
        self.assertIn('sum(outcomes.values()) != result.get("file_count")', workflow)


if __name__ == "__main__":
    unittest.main()
