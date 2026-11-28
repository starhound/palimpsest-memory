"""Full-content discovery cohorts must never silently omit failed work."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts/run_discovery.py"


class DiscoveryRunnerTests(unittest.TestCase):
    def run_fixture(self, sources, *, seconds="20", import_root=True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, content in sources.items():
                (root / name).write_text(content)
            report = root / "result.json"
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            if import_root:
                env["PYTHONPATH"] = str(ROOT)
            result = subprocess.run(
                [
                    sys.executable,
                    str(RUNNER),
                    "--start",
                    str(root),
                    "--workers",
                    "2",
                    "--deadline",
                    seconds,
                    "--report",
                    str(report),
                ],
                env=env,
                cwd=root,
                capture_output=True,
                text=True,
                timeout=30,
            )
            return result, json.loads(report.read_text()) if report.exists() else None

    def test_complete_discovery_runs_every_case_once_and_keeps_skips(self):
        source = "import unittest\nclass Cases(unittest.TestCase):\n def test_pass(self): pass\n @unittest.skip('synthetic explicit skip')\n def test_skip(self): pass\n"
        result, report = self.run_fixture({"test_a.py": source, "test_b.py": source})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(report["tests_run"], 4)
        self.assertEqual(report["skipped"], 2)
        self.assertEqual(report["discovered"], 4)
        self.assertEqual(len(set(report["executed_ids"])), 4)
        self.assertTrue(report["complete"])

    def test_executable_resolves_checkout_without_pythonpath_from_foreign_cwd(self):
        source = (
            "import unittest\n"
            "from pathlib import Path\n"
            "import evaluation.offline, scripts.check_docs, tests.retention_fixtures\n"
            "import palimpsest.store\n"
            "class Cases(unittest.TestCase):\n"
            " def test_checkout_identity(self):\n"
            "  for module in (evaluation.offline, scripts.check_docs, "
            "tests.retention_fixtures, palimpsest.store):\n"
            f"   self.assertTrue(Path(module.__file__).resolve().is_relative_to(Path({str(ROOT)!r})))\n"
        )
        result, report = self.run_fixture({"test_source.py": source}, import_root=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(report["tests_run"], 1)
        self.assertEqual(report["discovered"], 1)
        self.assertTrue(report["complete"])
        self.assertTrue(report["passed"])

    def test_failure_in_one_cohort_cannot_be_hidden_by_healthy_cohort(self):
        result, report = self.run_fixture(
            {
                "test_a.py": "import unittest\nclass Cases(unittest.TestCase):\n def test_bad(self): self.fail('synthetic assertion')\n",
                "test_b.py": "import unittest\nclass Cases(unittest.TestCase):\n def test_good(self): pass\n",
            }
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(report["tests_run"], 2)
        self.assertEqual(report["failures"], 1)
        self.assertFalse(report["passed"])
        self.assertTrue(report["complete"])
        self.assertIn("synthetic assertion", result.stdout + result.stderr)

    def test_changed_worker_inventory_is_not_certified(self):
        result, report = self.run_fixture(
            {
                "test_change.py": "import sys, unittest\nclass Cases(unittest.TestCase):\n def test_first(self): pass\nif '--manifest' not in sys.argv:\n Cases.test_second = lambda self: None\n"
            }
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(report)
        self.assertIn("changed worker discovery inventory", result.stderr)

    def test_idle_worker_claims_next_module_while_other_module_waits(self):
        # Case-count partitioning puts b and c together after a, leaving an idle
        # worker unable to unblock b. A whole-module queue must make progress.
        fast = "import unittest\nclass Cases(unittest.TestCase):\n" + "".join(
            f" def test_{i}(self): pass\n" for i in range(4)
        )
        blocked = (
            "import time, unittest\nfrom pathlib import Path\n"
            "class Cases(unittest.TestCase):\n"
            " def test_0(self):\n"
            "  end=time.monotonic()+3\n"
            "  marker=Path(__file__).with_name('released')\n"
            "  while not marker.exists() and time.monotonic()<end: time.sleep(0.01)\n"
            "  self.assertTrue(marker.exists(), 'idle worker did not claim releasing module')\n"
            " def test_1(self): pass\n def test_2(self): pass\n"
        )
        release = (
            "import unittest\nfrom pathlib import Path\n"
            "class Cases(unittest.TestCase):\n"
            " def test_0(self): Path(__file__).with_name('released').touch()\n"
            " def test_1(self): pass\n def test_2(self): pass\n"
        )
        result, report = self.run_fixture(
            {"test_a.py": fast, "test_b.py": blocked, "test_c.py": release}
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(report["complete"])
        self.assertTrue(report["passed"])
        self.assertEqual(report["tests_run"], 10)
        self.assertEqual(len(set(report["executed_ids"])), 10)

    def test_module_claim_keeps_duplicate_ids_and_fixture_lifecycle(self):
        # Imported TestCases are intentionally repeated by canonical discovery.
        # Scheduling must not deduplicate IDs or split their module fixtures.
        source = (
            "import unittest\nfrom pathlib import Path\n"
            "root=Path(__file__).parent\n"
            "def setUpModule():\n"
            " p=root/'setup'; p.write_text(p.read_text()+'x' if p.exists() else 'x')\n"
            "def tearDownModule():\n"
            " p=root/'teardown'; p.write_text(p.read_text()+'x' if p.exists() else 'x')\n"
            "class Cases(unittest.TestCase):\n"
            " def test_a(self): self.assertEqual((root/'setup').read_text(), 'x')\n"
            " def test_b(self): self.assertFalse((root/'teardown').exists())\n"
        )
        result, report = self.run_fixture(
            {"test_a.py": source, "test_b.py": "from test_a import Cases\n"}
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(report["tests_run"], 4)
        self.assertEqual(len(report["executed_ids"]), 4)
        self.assertEqual(len(set(report["executed_ids"])), 2)

    def test_workflow_retains_all_content_and_deadline_with_bounded_runner(self):
        workflow = (ROOT / ".github/workflows/pull-request.yml").read_text()
        self.assertIn(
            "python scripts/run_discovery.py --workers 2 --deadline 870", workflow
        )
        self.assertIn("unittest discover -s evaluation -p 'test_*.py' -q", workflow)
        self.assertIn(
            "Run complete test discovery\n        timeout-minutes: 20", workflow
        )
        self.assertNotIn("continue-on-error", workflow)
        release = (ROOT / ".github/workflows/release-gates.yml").read_text()
        self.assertIn("unittest discover -s tests", release)

    def test_import_failure_is_not_an_empty_success(self):
        result, report = self.run_fixture(
            {"test_bad.py": "raise RuntimeError('synthetic import refusal')\n"}
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(report)
        self.assertIn("synthetic import refusal", result.stderr)

    def test_worker_exit_without_receipt_cannot_certify_success(self):
        result, report = self.run_fixture(
            {
                "test_exit.py": "import os, unittest\nclass Cases(unittest.TestCase):\n def test_exit(self): os._exit(0)\n"
            }
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(report)
        self.assertIn("incomplete", result.stderr.lower())

    def test_deadline_stops_incomplete_worker_without_success_receipt(self):
        result, report = self.run_fixture(
            {
                "test_wait.py": "import time, unittest\nclass Cases(unittest.TestCase):\n def test_wait(self): time.sleep(30)\n"
            },
            seconds="0.5",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(report)
        self.assertIn("deadline", result.stderr.lower())


if __name__ == "__main__":
    unittest.main()
