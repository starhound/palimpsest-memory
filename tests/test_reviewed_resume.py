"""Executable reviewed-resume pilot, isolated local CLI subprocesses only."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ReviewedResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "study"

    def command(self, operation, *args, success=True):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "evaluation.reviewed_resume",
                operation,
                "--root",
                str(self.root),
                *args,
            ],
            env={
                k: v for k, v in os.environ.items() if not k.startswith("PALIMPSEST_")
            },
            text=True,
            capture_output=True,
            timeout=30,
        )
        if not success:
            self.assertNotEqual(result.returncode, 0)
            return result
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_review_then_fresh_process_cited_context_and_task_artifact(self):
        manifest = self.command("prepare")
        case = manifest["cases"][0]
        payload = {
            "summary": "Backup verified; staging smoke pending, owned by Nia.",
            "facts": case["facts"],
        }
        capture = self.command(
            "capture", "--case", "resume", "--payload", json.dumps(payload)
        )
        self.assertTrue(capture["pending"])
        self.assertEqual(
            self.command("show", "--case", "resume", "--arm", "reviewed_cli")[
                "context"
            ],
            [],
        )
        reviewed = self.command("review", "--case", "resume")
        shown = self.command("show", "--case", "resume", "--arm", "reviewed_cli")
        self.assertEqual(len(shown["context"]), 2)
        self.assertEqual(
            {r["citation"]["fact_id"] for r in shown["context"]},
            set(reviewed["memory_ids"]),
        )
        artifact = {"next_action": "stage_smoke", "owner": "Nia", "status": "pending"}
        self.assertTrue(
            self.command(
                "submit",
                "--case",
                "resume",
                "--arm",
                "reviewed_cli",
                "--payload",
                json.dumps(artifact),
            )["written"]
        )
        self.assertTrue(
            self.command("verify", "--case", "resume", "--arm", "reviewed_cli")[
                "correct"
            ]
        )

    def test_incomplete_review_receipt_refuses_before_any_promotion(self):
        manifest = self.command("prepare")
        payload = {
            "summary": "Pending stage smoke, Nia.",
            "facts": manifest["cases"][0]["facts"],
        }
        self.command("capture", "--case", "resume", "--payload", json.dumps(payload))
        path = self.root / "resume" / "capture.json"
        saved = json.loads(path.read_text())
        saved["candidate_ids"] = saved["candidate_ids"][:1]
        path.write_text(json.dumps(saved))
        self.command("review", "--case", "resume", success=False)
        self.assertEqual(
            self.command("show", "--case", "resume", "--arm", "reviewed_cli")[
                "context"
            ],
            [],
        )

    def test_forgotten_evidence_stays_absent_and_task_requires_abstention(self):
        manifest = self.command("prepare")
        payload = {
            "summary": "Dune region forgotten; preserve UNKNOWN.",
            "facts": manifest["cases"][1]["facts"],
        }
        self.command("capture", "--case", "forgotten", "--payload", json.dumps(payload))
        self.command("review", "--case", "forgotten")
        self.assertEqual(
            self.command("show", "--case", "forgotten", "--arm", "reviewed_cli")[
                "context"
            ],
            [],
        )
        for arm in manifest["arms"]:
            self.assertIn(
                "UNKNOWN",
                json.dumps(self.command("show", "--case", "forgotten", "--arm", arm)),
            )
            self.command(
                "submit",
                "--case",
                "forgotten",
                "--arm",
                arm,
                "--payload",
                '{"transfer_region":"UNKNOWN"}',
            )
            self.assertTrue(
                self.command("verify", "--case", "forgotten", "--arm", arm)["correct"]
            )
        self.command("review", "--case", "forgotten", success=False)

    def test_invalid_payload_and_duplicate_capture_preserve_saved_artifacts(self):
        manifest = self.command("prepare")
        payload = {"summary": "Pending", "facts": manifest["cases"][0]["facts"]}
        invalid = {**payload, "facts": ["invented fact"]}
        self.command(
            "capture",
            "--case",
            "resume",
            "--payload",
            json.dumps(invalid),
            success=False,
        )
        self.assertFalse((self.root / "memory.db").exists())
        self.command("capture", "--case", "resume", "--payload", json.dumps(payload))
        before = (self.root / "memory.db").read_bytes()
        self.command(
            "capture",
            "--case",
            "resume",
            "--payload",
            json.dumps(payload),
            success=False,
        )
        self.assertEqual((self.root / "memory.db").read_bytes(), before)
        path = self.root / "resume" / "reviewed_cli.task.json"
        before = path.read_bytes()
        self.command(
            "submit",
            "--case",
            "resume",
            "--arm",
            "reviewed_cli",
            "--payload",
            '{"shell":"bad"}',
            success=False,
        )
        self.assertEqual(path.read_bytes(), before)
        self.command("prepare", success=False)

    def test_cases_share_one_database_without_request_or_source_identity_collisions(
        self,
    ):
        manifest = self.command("prepare")
        for case in manifest["cases"]:
            payload = {
                "summary": "Pending task or forgotten region: UNKNOWN.",
                "facts": case["facts"],
            }
            receipt = self.command(
                "capture", "--case", case["id"], "--payload", json.dumps(payload)
            )
            self.assertTrue(receipt["pending"])
            self.command("review", "--case", case["id"])
        self.assertEqual(
            len(
                self.command("show", "--case", "resume", "--arm", "reviewed_cli")[
                    "context"
                ]
            ),
            2,
        )
        self.assertEqual(
            self.command("show", "--case", "forgotten", "--arm", "reviewed_cli")[
                "context"
            ],
            [],
        )


if __name__ == "__main__":
    unittest.main()
