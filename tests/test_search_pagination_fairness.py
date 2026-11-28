"""Concurrent principal fairness and starvation scenarios for search cursors."""

import unittest

from evaluation.benchmarks.search_cursor_fairness import run_benchmark


class SearchPaginationFairnessTests(unittest.TestCase):
    def test_concurrent_round_robin_admission_expiry_and_revocation(self):
        report = run_benchmark()
        self.assertEqual(
            report["scenario"], "concurrent_fixed_snapshot_principal_quota_v1"
        )
        self.assertEqual(report["admission_jain_fairness"], 1.0)
        self.assertEqual(
            report["admitted_per_principal"],
            {f"cursor-load-agent-{i:02d}": 2 for i in range(8)},
        )
        self.assertEqual(
            report["refused_per_principal"],
            {f"cursor-load-agent-{i:02d}": 1 for i in range(8)},
        )
        self.assertEqual([item["admitted"] for item in report["rounds"]], [8, 8, 0])
        self.assertEqual([item["refused"] for item in report["rounds"]], [0, 0, 8])
        self.assertTrue(all(item["latency"]["count"] == 8 for item in report["rounds"]))
        self.assertTrue(
            all(value == 6 for value in report["continuation_counts"].values())
        )
        self.assertEqual(report["identity_isolation"], "passed")
        self.assertEqual(report["complete_or_refuse"], "passed")
        self.assertEqual(
            report["revocation_and_expiry_recovery"]["revoked_continuation"], "refused"
        )
        self.assertEqual(
            report["revocation_and_expiry_recovery"]["live_principals_re_admitted"], 7
        )
        starvation = report["late_arrival_starvation"]
        self.assertEqual(starvation["early_principals"], 4)
        self.assertEqual(set(starvation["early_snapshots_per_principal"].values()), {4})
        self.assertEqual(starvation["late_admitted_while_full"], 0)
        self.assertEqual(starvation["late_refused_while_full"], 3)
        self.assertEqual(starvation["late_admitted_after_expiry"], 3)


if __name__ == "__main__":
    unittest.main()
