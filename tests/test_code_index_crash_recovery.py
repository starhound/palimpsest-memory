"""Issue 297: abrupt process death never publishes a partial code snapshot."""

import importlib.util
import json
import signal
import unittest

from evaluation.code_index_crash_recovery import run_experiment


@unittest.skipUnless(
    importlib.util.find_spec("palimpsest") and hasattr(signal, "SIGKILL"),
    "requires a POSIX process-kill environment",
)
class CodeIndexCrashRecoveryTests(unittest.TestCase):
    def test_sigkill_phases_recover_old_or_complete_index_snapshot(self):
        report = run_experiment()
        self.assertEqual(report["experiment_version"], "code-index-crash-recovery-v1")
        self.assertEqual(report["dataset_version"], "code-index-crash-history-v1")
        self.assertEqual(report["sqlite_settings"]["synchronous_name"], "FULL")
        self.assertEqual(report["summary"]["requested_crash_phases"], 5)
        self.assertEqual(report["summary"]["sigkill_phases_reached"], 5)
        self.assertEqual(report["summary"]["precommit_phases_preserved_baseline"], 4)
        self.assertTrue(report["summary"]["postcommit_phase_recovered_complete_target"])
        self.assertFalse(report["summary"]["power_loss_certification"])
        self.assertEqual(
            [phase["phase"] for phase in report["killed_phases"]],
            [
                "before_first_file_write",
                "after_first_file_write",
                "before_first_edge_write",
                "after_first_edge_write",
                "after_commit",
            ],
        )
        self.assertTrue(
            all(
                phase["returncode"] == -signal.SIGKILL
                for phase in report["killed_phases"]
            )
        )
        self.assertEqual(
            [phase["recovered_state"] for phase in report["killed_phases"]],
            ["committed_baseline"] * 4 + ["complete_target"],
        )
        self.assertEqual(
            [phase["baseline_snapshot_match"] for phase in report["killed_phases"]],
            [True] * 4 + [False],
        )
        self.assertGreater(report["summary"]["target_edges"], 0)
        self.assertGreater(report["summary"]["target_search_documents"], 0)
