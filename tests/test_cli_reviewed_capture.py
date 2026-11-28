"""Trusted-local CLI review workflow; real subprocesses and disposable SQLite only."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ReviewedCaptureCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "memory.db"

    def run_cli(self, *args, workspace="study", success=True, path=None):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(path or self.path),
                "--namespace",
                "cli-study",
                "--workspace",
                workspace,
                *args,
            ],
            env={
                k: v for k, v in os.environ.items() if not k.startswith("PALIMPSEST_")
            },
            capture_output=True,
            text=True,
            timeout=15,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def capture(
        self, turn="step", content="Remember that Cedar | step:0 | Verify backup"
    ):
        return self.run_cli(
            "ingest-turn",
            "conversation",
            "session-A",
            turn,
            content,
            "--request-id",
            "capture-" + turn,
            "--observed-at",
            "2026-11-01T00:00:00Z",
            "--retention",
            "durable",
            "--extractor-version",
            "explicit-v1",
        )

    def test_explicit_capture_is_pending_and_replayable_not_durable(self):
        receipt = self.capture()
        self.assertIsNotNone(receipt["candidate_id"])
        self.assertEqual(self.capture(), receipt)
        recall = self.run_cli("bsc-sequence-recall", "Cedar")
        self.assertEqual(recall["results"], [])
        ordinary = self.capture(
            "ordinary", "Cedar ordinary prose is not an explicit directive"
        )
        self.assertIsNone(ordinary["candidate_id"])
        self.assertEqual(ordinary["status"], "ignored")

    def test_pending_review_lists_and_inspects_without_writing(self):
        receipt = self.capture()
        before = self.path.read_bytes()
        listed = self.run_cli("candidate-list", "--status", "pending", "--limit", "5")
        self.assertEqual(
            [row["id"] for row in listed["results"]], [receipt["candidate_id"]]
        )
        candidate = self.run_cli("candidate-inspect", receipt["candidate_id"])
        self.assertEqual(candidate["content"], "Cedar | step:0 | Verify backup")
        self.assertEqual(candidate["source_turn_id"], receipt["source_turn_id"])
        self.assertEqual(candidate["status"], "pending")
        explanation = self.run_cli("candidate-explain", receipt["candidate_id"])
        self.assertTrue(explanation["requires_explicit_review"])
        self.assertIsNotNone(explanation["explanation"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(
            self.run_cli("candidate-list", workspace="other")["results"], []
        )
        missing = self.path.parent / "absent" / "missing.db"
        self.run_cli("candidate-list", path=missing, success=False)
        self.run_cli(
            "candidate-inspect", receipt["candidate_id"], path=missing, success=False
        )
        self.assertFalse(missing.parent.exists())

    def test_read_only_service_candidate_inspection_keeps_actor_fence(self):
        from palimpsest.identity import Identity
        from palimpsest.service import Service
        from palimpsest.store import Store

        store = Store(self.path, namespace="cli-study", workspace="study")
        owner = Identity("owner", "fixture", "study")
        service = Service(store, require_principal=True)
        receipt = service.dispatch(
            "ingest_turn",
            {
                "conversation_id": "c",
                "session_id": "s",
                "turn_id": "t",
                "content": "Remember that Cedar | step:0 | Verify backup",
            },
            principal=owner,
        )
        reader = Service(
            Store(
                self.path,
                namespace="cli-study",
                workspace="study",
                read_only=True,
                initialize=False,
            ),
            require_principal=True,
        )
        before = self.path.read_bytes()
        row = reader.dispatch(
            "candidate_inspect", {"id": receipt["candidate_id"]}, principal=owner
        )
        self.assertEqual(row["content"], "Cedar | step:0 | Verify backup")
        with self.assertRaises(PermissionError):
            reader.dispatch(
                "candidate_inspect",
                {"id": receipt["candidate_id"]},
                principal=Identity("foreign", "fixture", "study"),
            )
        self.assertEqual(self.path.read_bytes(), before)

    def test_reviewed_approval_enables_fresh_process_recall_and_forget(self):
        receipt = self.capture()
        candidate = self.run_cli("candidate-inspect", receipt["candidate_id"])
        self.assertEqual(candidate["content"], "Cedar | step:0 | Verify backup")
        self.assertEqual(self.run_cli("bsc-sequence-recall", "Cedar")["results"], [])
        approved = self.run_cli(
            "candidate-approve",
            candidate["id"],
            "--request-id",
            "approve-step",
            "--source",
            "synthetic:review",
            "--category",
            "general",
        )
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(
            self.run_cli(
                "candidate-approve",
                candidate["id"],
                "--request-id",
                "approve-step",
                "--source",
                "synthetic:review",
                "--category",
                "general",
            ),
            approved,
        )
        self.run_cli(
            "candidate-approve",
            candidate["id"],
            "--request-id",
            "approve-step",
            "--source",
            "changed",
            "--category",
            "general",
            success=False,
        )
        row = self.run_cli("bsc-sequence-recall", "Cedar")["results"][0]
        self.assertEqual((row["position"], row["value"]), (0, "Verify backup"))
        self.assertEqual(row["citation"]["fact_id"], approved["memory_id"])
        self.assertEqual(
            self.run_cli("provenance-inspect", approved["memory_id"])["classification"],
            "verified",
        )
        self.assertEqual(
            self.run_cli("bsc-sequence-recall", "Cedar", workspace="other")["results"],
            [],
        )
        self.assertEqual(self.run_cli("bsc-sequence-recall", "Unknown")["results"], [])
        self.run_cli("forget", approved["memory_id"], "--request-id", "forget-step")
        self.assertEqual(self.run_cli("bsc-sequence-recall", "Cedar")["results"], [])
        missing = self.path.parent / "absent" / "missing.db"
        self.run_cli("candidate-approve", candidate["id"], path=missing, success=False)
        self.assertFalse(missing.parent.exists())

    def test_rejection_never_promotes_and_replays_without_new_mutation(self):
        receipt = self.capture()
        rejected = self.run_cli(
            "candidate-reject",
            receipt["candidate_id"],
            "--error",
            "user-declined",
            "--request-id",
            "reject-step",
        )
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(
            self.run_cli(
                "candidate-reject",
                receipt["candidate_id"],
                "--error",
                "user-declined",
                "--request-id",
                "reject-step",
            ),
            rejected,
        )
        self.run_cli("candidate-approve", receipt["candidate_id"], success=False)
        self.assertEqual(self.run_cli("bsc-sequence-recall", "Cedar")["results"], [])
        missing = self.path.parent / "absent" / "missing.db"
        self.run_cli(
            "candidate-reject", receipt["candidate_id"], path=missing, success=False
        )
        self.assertFalse(missing.parent.exists())

    def test_cli_preserves_secret_quarantine_consent_and_scope_refusal(self):
        receipt = self.capture()
        self.run_cli(
            "candidate-approve",
            receipt["candidate_id"],
            workspace="other",
            success=False,
        )
        secret = self.capture("secret", "Remember that password=synthetic-cli-secret")
        self.assertEqual(secret["status"], "rejected_secret")
        self.assertIsNone(secret["candidate_id"])
        self.assertNotIn(b"synthetic-cli-secret", self.path.read_bytes())
        self.run_cli(
            "capture-consent-set",
            "--state",
            "revoked",
            "--retention",
            "durable",
            "--existing-history",
            "retain",
            "--source",
            "synthetic:user-revoked",
            "--expected-version",
            "0",
        )
        refused = self.run_cli(
            "candidate-approve", receipt["candidate_id"], success=False
        )
        self.assertIn("consent_revoked", refused.stderr)
        blocked = self.capture(
            "blocked", "Remember that Cedar | step:1 | Must remain pending"
        )
        self.assertIsNone(blocked["candidate_id"])
        self.assertEqual(self.run_cli("bsc-sequence-recall", "Cedar")["results"], [])

    def test_executable_resume_example_matches_frozen_tool_and_summary_baselines(self):
        result = subprocess.run(
            [sys.executable, "-m", "scripts.benchmark_reviewed_cli"],
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["version"], "reviewed-cli-resume-v1")
        self.assertTrue(report["all_artifacts_equal"])
        self.assertEqual(report["source_records"], 2)
        self.assertTrue(report["citation_bindings_verified"])
        self.assertEqual(report["after_forget_positions"], [1])
        self.assertFalse(report["model_task_gain_measured"])
        self.assertEqual(
            [arm["name"] for arm in report["arms"]],
            ["ordinary_tools", "good_summary", "reviewed_cli"],
        )
        self.assertTrue(all(arm["artifact_correct"] for arm in report["arms"]))


if __name__ == "__main__":
    unittest.main()
