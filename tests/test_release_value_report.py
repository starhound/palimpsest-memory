"""Public read-only release-value report contract; disposable evidence only."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEAD = "a" * 40


class ReleaseValueReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manifest = {
            "version": "release-value-bundle-v1",
            "head": HEAD,
            "required_jobs": ["Full suite / Python 3.14"],
            "ci": self.artifact(
                "ci.json",
                {
                    "headSha": HEAD,
                    "status": "completed",
                    "conclusion": "success",
                    "jobs": [
                        {
                            "name": "Full suite / Python 3.14",
                            "status": "completed",
                            "conclusion": "success",
                        }
                    ],
                },
            ),
            "workflows": [
                {
                    "id": "reviewed-resume",
                    "head": HEAD,
                    "command": "python -m evaluation.reviewed_resume verify",
                    "actual": self.artifact(
                        "task.json", {"next_action": "stage_smoke", "status": "pending"}
                    ),
                    "expected": self.artifact(
                        "expected.json",
                        {"next_action": "stage_smoke", "status": "pending"},
                    ),
                }
            ],
            "safety": [
                {
                    "id": "forget",
                    "head": HEAD,
                    "test_id": "tests.test_fixture.Controls.test_forget",
                    "log": self.artifact(
                        "safety.log",
                        "test_forget (tests.test_fixture.Controls.test_forget) ... ok\n\nRan 1 test in 0.001s\n\nOK\n",
                    ),
                }
            ],
            "study": {
                "head": "b" * 40,
                "classification": "historical",
                "cases": ["resume"],
                "observations": [],
                "claimed_correct": {
                    "ordinary_tools": 1,
                    "good_summary": 1,
                    "palimpsest": 1,
                },
            },
            "availability": {
                "vendors": [
                    {
                        "id": "example-vendor",
                        "live_verified": False,
                        "production_enabled": False,
                    }
                ],
                "missing_tasks": ["real-conversation-benefit"],
                "production_activation": "not_activated",
            },
        }
        for arm in ("ordinary_tools", "good_summary", "palimpsest"):
            self.manifest["study"]["observations"].append(
                {
                    "case": "resume",
                    "arm": arm,
                    "session_id": "isolated-" + arm,
                    "completed": True,
                    "actual": self.manifest["workflows"][0]["actual"],
                    "expected": self.manifest["workflows"][0]["expected"],
                    "context_bytes": 100,
                    "elapsed_ms": 1.5,
                }
            )

    def artifact(self, name, value):
        data = (
            value.encode()
            if isinstance(value, str)
            else json.dumps(value, sort_keys=True).encode()
        )
        (self.root / name).write_bytes(data)
        return {"path": name, "sha256": hashlib.sha256(data).hexdigest()}

    def run_report(self, **kwargs):
        data = json.dumps(self.manifest, sort_keys=True).encode()
        (self.root / "manifest.json").write_bytes(data)
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "evaluation.release_value_report",
                "--bundle",
                str(self.root),
                "--manifest-sha256",
                kwargs.get("digest", hashlib.sha256(data).hexdigest()),
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_public_command_combines_evidence_without_claiming_release_or_gain(self):
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        result = self.run_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["head"], HEAD)
        self.assertEqual(report["ci"]["required_passed"], 1)
        self.assertEqual(report["workflows"]["correct"], 1)
        self.assertEqual(report["safety"]["passed"], 1)
        self.assertEqual(
            report["matched_outcomes"]["correct"],
            {"ordinary_tools": 1, "good_summary": 1, "palimpsest": 1},
        )
        self.assertFalse(report["matched_outcomes"]["gain_demonstrated"])
        self.assertEqual(report["matched_outcomes"]["classification"], "historical")
        self.assertFalse(report["origin_authenticity_verified"])
        self.assertFalse(report["release_authorized"])
        self.assertEqual(report["availability"], self.manifest["availability"])
        for name, content in before.items():
            self.assertEqual((self.root / name).read_bytes(), content)
        self.assertEqual(
            {p.name for p in self.root.iterdir()}, set(before) | {"manifest.json"}
        )

    def test_candidate_receipts_cannot_borrow_another_heads_success(self):
        import copy

        original = copy.deepcopy(self.manifest)
        original_ci = (self.root / "ci.json").read_bytes()
        for location in ("ci", "workflow", "safety", "study"):
            with self.subTest(location=location):
                self.manifest = copy.deepcopy(original)
                (self.root / "ci.json").write_bytes(original_ci)
                if location == "ci":
                    ci = json.loads((self.root / "ci.json").read_text())
                    ci["headSha"] = "c" * 40
                    self.manifest["ci"] = self.artifact("ci.json", ci)
                elif location == "study":
                    self.manifest["study"]["classification"] = "candidate"
                else:
                    key = "workflows" if location == "workflow" else "safety"
                    self.manifest[key][0]["head"] = "c" * 40
                result = self.run_report()
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr, "release_value_report: invalid_evidence\n"
                )

    def test_matched_cohort_cannot_fabricate_counts_or_change_the_oracle(self):
        import copy

        original = copy.deepcopy(self.manifest)
        for change in (
            "total",
            "missing",
            "duplicate",
            "session",
            "oracle",
            "empty",
            "boolean",
        ):
            with self.subTest(change=change):
                self.manifest = copy.deepcopy(original)
                study = self.manifest["study"]
                if change == "total":
                    study["claimed_correct"]["palimpsest"] = 99
                elif change == "missing":
                    study["observations"].pop()
                elif change == "duplicate":
                    study["observations"][-1] = study["observations"][0]
                elif change == "session":
                    study["observations"][-1]["session_id"] = study["observations"][0][
                        "session_id"
                    ]
                elif change == "oracle":
                    study["observations"][-1]["expected"] = self.artifact(
                        "different-oracle.json", {"status": "done"}
                    )
                elif change == "empty":
                    study["cases"] = []
                    study["observations"] = []
                    study["claimed_correct"] = dict.fromkeys(
                        study["claimed_correct"], 0
                    )
                else:
                    study["observations"][-1]["completed"] = "yes"
                result = self.run_report()
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(result.stdout, "")

    def test_empty_or_ambiguous_evidence_cannot_manufacture_gate_success(self):
        import copy

        original = copy.deepcopy(self.manifest)
        original_ci = json.loads((self.root / "ci.json").read_text())
        for change in (
            "empty_jobs",
            "duplicate_jobs",
            "missing_job",
            "duplicate_required",
            "ci_pending",
            "empty_workflows",
            "empty_safety",
            "missing_availability",
            "version",
            "head",
        ):
            with self.subTest(change=change):
                self.manifest = copy.deepcopy(original)
                ci = copy.deepcopy(original_ci)
                if change == "empty_jobs":
                    self.manifest["required_jobs"] = []
                elif change == "duplicate_jobs":
                    ci["jobs"].append(copy.deepcopy(ci["jobs"][0]))
                elif change == "missing_job":
                    ci["jobs"] = []
                elif change == "duplicate_required":
                    self.manifest["required_jobs"] *= 2
                elif change == "ci_pending":
                    ci["jobs"][0]["status"] = "in_progress"
                elif change == "empty_workflows":
                    self.manifest["workflows"] = []
                elif change == "empty_safety":
                    self.manifest["safety"] = []
                elif change == "missing_availability":
                    self.manifest["availability"] = {}
                elif change == "version":
                    self.manifest["version"] = "future"
                else:
                    self.manifest["head"] = "not-a-commit"
                    ci["headSha"] = "not-a-commit"
                    self.manifest["workflows"][0]["head"] = "not-a-commit"
                    self.manifest["safety"][0]["head"] = "not-a-commit"
                self.manifest["ci"] = self.artifact("ci.json", ci)
                result = self.run_report()
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(result.stdout, "")

    def test_bundle_reads_refuse_path_escape_symlinks_and_oversize_files(self):
        import copy

        original = copy.deepcopy(self.manifest)
        content = (self.root / "task.json").read_bytes()
        (self.root / "link.json").symlink_to(self.root / "task.json")
        (self.root / "parent-link").symlink_to(self.root, target_is_directory=True)
        (self.root / "big.json").write_bytes(b" " * (4 * 1024 * 1024) + content)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        outside_path = Path(outside.name) / "outside.json"
        outside_path.write_bytes(content)
        for path in (
            str(outside_path),
            os.path.relpath(outside_path, self.root),
            "link.json",
            "parent-link/task.json",
            "big.json",
        ):
            with self.subTest(path=path):
                self.manifest = copy.deepcopy(original)
                data = (self.root / path).read_bytes()
                self.manifest["workflows"][0]["actual"] = {
                    "path": path,
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
                result = self.run_report()
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr, "release_value_report: invalid_evidence\n"
                )

    def test_control_success_requires_exact_named_test_and_final_runner_result(self):
        for log in (
            "unrelated text tests.test_fixture.Controls.test_forget) ... ok\nRan 1 test in 0.001s\nOK\n",
            "test_forget (tests.test_fixture.Controls.test_forget) ... ok\n",
            ("test_forget (tests.test_fixture.Controls.test_forget) ... ok\n" * 2)
            + "Ran 2 tests in 0.001s\nOK\n",
        ):
            with self.subTest(log=log):
                self.manifest["safety"][0]["log"] = self.artifact("safety.log", log)
                result = self.run_report()
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(result.stdout, "")

    def test_report_retains_losses_failed_controls_and_real_costs(self):
        self.manifest["study"]["observations"][-1]["actual"] = self.artifact(
            "wrong.json", {"status": "done"}
        )
        self.manifest["study"]["claimed_correct"]["palimpsest"] = 0
        self.manifest["workflows"][0]["actual"] = self.manifest["study"][
            "observations"
        ][-1]["actual"]
        self.manifest["safety"][0]["log"] = self.artifact(
            "safety.log",
            "test_forget (tests.test_fixture.Controls.test_forget) ... FAIL\nRan 1 test in 0.001s\nFAILED (failures=1)\n",
        )
        ci = json.loads((self.root / "ci.json").read_text())
        ci["conclusion"] = ci["jobs"][0]["conclusion"] = "failure"
        self.manifest["ci"] = self.artifact("ci.json", ci)
        result = self.run_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["ci"]["required_passed"], 0)
        self.assertEqual(report["workflows"]["correct"], 0)
        self.assertEqual(report["safety"]["passed"], 0)
        self.assertFalse(report["safety"]["rows"][0]["suite_passed"])
        outcome = report["matched_outcomes"]
        self.assertEqual(
            outcome.get("comparisons", {}).get("ordinary_tools"),
            {"wins": 0, "losses": 1, "ties": 0, "paired": 1},
        )
        self.assertEqual(outcome["costs"]["palimpsest"]["context_bytes"], [100])
        self.assertEqual(outcome["costs"]["palimpsest"]["elapsed_ms"], [1.5])
        self.assertFalse(outcome["gain_demonstrated"])

    def test_typed_artifacts_and_incomplete_population_cannot_claim_gain(self):
        self.manifest["workflows"][0]["actual"] = self.artifact(
            "typed-actual.json", {"status": True}
        )
        self.manifest["workflows"][0]["expected"] = self.artifact(
            "typed-expected.json", {"status": 1}
        )
        self.manifest["study"]["observations"][0]["completed"] = False
        self.manifest["study"]["claimed_correct"]["ordinary_tools"] = 0
        self.manifest["study"]["observations"][1]["completed"] = False
        self.manifest["study"]["claimed_correct"]["good_summary"] = 0
        result = self.run_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["workflows"]["correct"], 0)
        self.assertFalse(report["matched_outcomes"]["gain_demonstrated"])
        self.assertEqual(report["matched_outcomes"]["completed"], 1)

    def test_malformed_receipts_fail_with_fixed_diagnostics_not_input_echo(self):
        import copy

        original = copy.deepcopy(self.manifest)
        for change in (
            "duplicate_json",
            "nonfinite_json",
            "overflow_json",
            "bad_cost",
            "overflow_cost",
            "extra_availability",
            "empty_session",
            "bad_vendor",
        ):
            with self.subTest(change=change):
                self.manifest = copy.deepcopy(original)
                if change in ("duplicate_json", "nonfinite_json"):
                    raw = (
                        '{"SENSITIVE_SYNTHETIC":1,"SENSITIVE_SYNTHETIC":2}'
                        if change == "duplicate_json"
                        else '{"SENSITIVE_SYNTHETIC":NaN}'
                    )
                    self.manifest["workflows"][0]["actual"] = self.artifact(
                        "malformed.json", raw
                    )
                elif change == "overflow_json":
                    self.manifest["workflows"][0]["actual"] = self.artifact(
                        "malformed.json", '{"SENSITIVE_SYNTHETIC":1e400}'
                    )
                elif change == "bad_cost":
                    self.manifest["study"]["observations"][0]["context_bytes"] = True
                elif change == "overflow_cost":
                    self.manifest["study"]["observations"][0]["elapsed_ms"] = 10**400
                elif change == "extra_availability":
                    self.manifest["availability"]["SENSITIVE_SYNTHETIC"] = "never echo"
                elif change == "empty_session":
                    self.manifest["study"]["observations"][0]["session_id"] = ""
                else:
                    self.manifest["availability"]["vendors"][0][
                        "production_enabled"
                    ] = "SENSITIVE_SYNTHETIC"
                result = self.run_report()
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr, "release_value_report: invalid_evidence\n"
                )

    def test_missing_changed_or_untrusted_artifacts_produce_no_report(self):
        for action in ("missing", "changed", "manifest_digest"):
            with self.subTest(action=action):
                content = {"next_action": "stage_smoke", "status": "pending"}
                self.artifact("task.json", content)
                if action == "missing":
                    (self.root / "task.json").unlink()
                elif action == "changed":
                    (self.root / "task.json").write_text("SENSITIVE_SYNTHETIC")
                result = (
                    self.run_report(digest="0" * 64)
                    if action == "manifest_digest"
                    else self.run_report()
                )
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr, "release_value_report: invalid_evidence\n"
                )

    def test_report_metadata_cannot_echo_arbitrary_command_objects(self):
        self.manifest["workflows"][0]["command"] = {
            "SENSITIVE_SYNTHETIC": "not a command"
        }
        result = self.run_report()
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "release_value_report: invalid_evidence\n")

if __name__ == "__main__":
    unittest.main()
