"""Executable primitive experiment, independent of production stores/providers."""

import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BSCInterferenceTests(unittest.TestCase):
    def test_executable_has_frozen_manifest_and_truthful_cohort_counts(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/benchmark_bsc_interference.py")],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["version"], "bsc-interference-v1")
        manifest = report["manifest"]
        canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(
            report["manifest_sha256"], hashlib.sha256(canonical).hexdigest()
        )
        self.assertEqual(manifest["seed"], "palimpsest-bsc-interference-v1")
        self.assertEqual(manifest["dimensions"], [256, 257, 1024, 8192])
        self.assertEqual(manifest["member_counts"], [1, 2, 3, 8, 16, 32])
        self.assertEqual(manifest["threshold"], 0.2)
        self.assertEqual(manifest["repetitions"], 3)
        self.assertEqual(manifest["nonmembers_per_case"], 32)
        self.assertEqual(len(report["cases"]), 216)
        for case in report["cases"]:
            self.assertEqual(len(case["members"]), case["member_count"])
            self.assertEqual(len(case["nonmembers"]), 32)
            self.assertFalse(set(case["members"]) & set(case["nonmembers"]))
            self.assertEqual(
                case["members_above_threshold"],
                sum(x >= 0.2 for x in case["member_similarities"]),
            )
            self.assertEqual(
                case["nonmembers_above_threshold"],
                sum(x >= 0.2 for x in case["nonmember_similarities"]),
            )
            self.assertEqual(len(case["member_similarities"]), case["member_count"])
            self.assertEqual(len(case["nonmember_similarities"]), 32)
        self.assertFalse(report["semantic_or_task_benefit_measured"])
        self.assertFalse(report["production_writes"])

    def test_scores_and_controls_match_independent_bit_vote_oracle(self):
        from evaluation.bsc_interference import run
        from palimpsest.holographic import atomic, bundle, similarity

        report = run()
        self.assertEqual(len(report["controls"]), 4)
        for control in report["controls"]:
            d = control["dimensions"]
            a, b, c = [atomic("interference-control:" + s, d) for s in "abc"]
            self.assertTrue(control["repeated_vote_preserves_majority"])
            self.assertEqual(bundle([a, a, b], d), a)
            self.assertTrue(control["non_associative"])
            self.assertNotEqual(bundle([a, b, c], d), bundle([bundle([a, b], d), c], d))
        for case in report["cases"]:
            d, n = case["dimensions"], case["member_count"]
            vectors = [atomic(s, d) for s in case["members"]]
            if case["tie_policy"] == "native-content-derived":
                encoded = bundle(vectors, d)
            else:
                # Independent deliberately slow bit-majority oracle.
                bits = [sum((v >> i) & 1 for v in vectors) for i in range(d)]
                encoded = sum(
                    1 << i
                    for i, votes in enumerate(bits)
                    if 2 * votes > n or (2 * votes == n and case["tie_policy"] == "one")
                )
            self.assertEqual(
                case["member_similarities"],
                [similarity(encoded, v, d) for v in vectors],
            )
            self.assertEqual(
                case["nonmember_similarities"],
                [similarity(encoded, atomic(s, d), d) for s in case["nonmembers"]],
            )
            ranked = sorted(
                zip(
                    case["members"] + case["nonmembers"],
                    case["member_similarities"] + case["nonmember_similarities"],
                    strict=True,
                ),
                key=lambda item: (-item[1], item[0]),
            )
            self.assertEqual(
                case["members_in_top_k"],
                sum(s in case["members"] for s, _ in ranked[:n]),
            )
        for summary in report["summaries"]:
            cohort = [
                c
                for c in report["cases"]
                if (c["dimensions"], c["member_count"], c["tie_policy"])
                == (
                    summary["dimensions"],
                    summary["member_count"],
                    summary["tie_policy"],
                )
            ]
            self.assertEqual(len(cohort), 3)
            for field in (
                "members_above_threshold",
                "nonmembers_above_threshold",
                "members_in_top_k",
            ):
                self.assertEqual(summary[field], sum(c[field] for c in cohort))
            self.assertEqual(summary["member_trials"], 3 * summary["member_count"])
            self.assertEqual(summary["nonmember_trials"], 96)

    def test_report_binds_actual_source_and_execution_identity(self):
        from evaluation.bsc_interference import run
        from palimpsest import holographic

        report = run()
        provenance = report["provenance"]
        self.assertEqual(provenance["cwd"], str(Path.cwd().resolve()))
        self.assertEqual(provenance["repository"], str(ROOT))
        self.assertEqual(
            provenance["engine_module"], str(Path(holographic.__file__).resolve())
        )
        self.assertEqual(provenance["python"], sys.version.split()[0])
        self.assertEqual(provenance["interpreter"], sys.executable)
        self.assertEqual(len(provenance["git_head"]), 40)
        self.assertTrue(provenance["host"])
        self.assertEqual(
            set(provenance["source_sha256"]),
            {
                "palimpsest/domains/bsc/holographic.py",
                "evaluation/bsc_interference.py",
                "scripts/benchmark_bsc_interference.py",
            },
        )
        for path, digest in provenance["source_sha256"].items():
            self.assertEqual(
                digest, hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
            )


if __name__ == "__main__":
    unittest.main()
