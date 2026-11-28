"""Native text hybrid retrieval through the real read-only human CLI."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class NativeHybridCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path, namespace="fixture", workspace="study")
        Service(self.store)
        self.fact = remember_verified(
            self.store, "Cedar review requires a verified backup", "fixture"
        )

    def cli(self, *arguments, path=None, workspace="study", operation="search-hybrid"):
        env = dict(os.environ, PYTHONPATH=".")
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(path or self.path),
                "--namespace",
                "fixture",
                "--workspace",
                workspace,
                operation,
                *arguments,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )

    def test_real_cli_returns_complete_canonical_native_envelope_without_writes(self):
        self.store.bsc_rebuild([self.fact["id"]])
        before = self.path.read_bytes()
        expected = Service(
            Store(
                self.path,
                namespace="fixture",
                workspace="study",
                read_only=True,
                initialize=False,
            )
        ).dispatch(
            "search_hybrid", {"query": "Cedar review", "limit": 2, "prefetch": False}
        )
        result = self.cli("Cedar review", "--limit", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        actual = json.loads(result.stdout)
        self.assertEqual(actual, expected)
        row = actual["results"][0]
        self.assertEqual(row["id"], self.fact["id"])
        self.assertEqual(row["native_hms_version"], "native-hms-v1")
        self.assertEqual(row["native_hms_status"], "scored")
        self.assertEqual(row["citation"]["fact_id"], self.fact["id"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_prefetch_and_as_of_reach_canonical_policy_without_writes(self):
        from datetime import datetime, timezone

        remember_verified(
            self.store,
            "Cedar review operational instructions",
            "fixture",
            category="operational",
        )
        instant = datetime.now(timezone.utc).isoformat()
        expected = Service(
            Store(
                self.path,
                namespace="fixture",
                workspace="study",
                read_only=True,
                initialize=False,
            )
        ).dispatch(
            "search_hybrid",
            {"query": "Cedar review", "limit": 5, "prefetch": True, "as_of": instant},
        )
        before = self.path.read_bytes()
        result = self.cli("Cedar review", "--prefetch", "--as-of", instant)
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = json.loads(result.stdout)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["as_of"], instant)
        self.assertEqual([r["id"] for r in actual["results"]], [self.fact["id"]])
        self.assertEqual(self.path.read_bytes(), before)

    def test_refuses_missing_database_without_creating_parent(self):
        missing = self.path.parent / "absent" / "memory.db"
        result = self.cli("Cedar review", path=missing)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("existing memory database required", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(missing.parent.exists())

    def test_canonical_bounds_and_unsupported_options_refuse_without_writes(self):
        before = self.path.read_bytes()
        for arguments in (
            ("--limit", "0"),
            ("--limit", "21"),
            ("--as-of", "invalid"),
            ("--provider", "unselected"),
        ):
            with self.subTest(arguments=arguments):
                result = self.cli("Cedar review", *arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.path.read_bytes(), before)

    def test_fresh_cli_scope_provenance_unrelated_and_forget_controls(self):
        legacy = self.store.remember("Cedar review unverified note", "fixture")
        before = self.path.read_bytes()
        result = self.cli("Cedar review")
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = json.loads(result.stdout)
        self.assertEqual([r["id"] for r in actual["results"]], [self.fact["id"]])
        self.assertNotIn(legacy["id"], result.stdout)
        for query, workspace in (
            ("unrelated ocean", "study"),
            ("Cedar review", "foreign"),
        ):
            with self.subTest(query=query, workspace=workspace):
                result = self.cli(query, workspace=workspace)
                self.assertEqual(result.returncode, 0, result.stderr)
                actual = json.loads(result.stdout)
                self.assertEqual(actual["results"], [])
                self.assertEqual(actual["retrieval_status"], "insufficient_evidence")
        self.assertEqual(self.path.read_bytes(), before)
        self.store.forget(self.fact["id"])
        forgotten = self.path.read_bytes()
        result = self.cli("Cedar review")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["results"], [])
        self.assertEqual(self.path.read_bytes(), forgotten)

    def test_reviewed_capture_later_cli_recall_correction_and_forget(self):
        content = "Cedar release | requirement | verified backup."
        captured = self.cli(
            "conversation",
            "session-A",
            "turn-1",
            "Remember that " + content,
            "--request-id",
            "capture-1",
            operation="ingest-turn",
        )
        self.assertEqual(captured.returncode, 0, captured.stderr)
        candidate_id = json.loads(captured.stdout)["candidate_id"]
        inspected = self.cli(candidate_id, operation="candidate-inspect")
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        self.assertEqual(json.loads(inspected.stdout)["content"], content)
        self.assertEqual(json.loads(inspected.stdout)["status"], "pending")
        pending = self.cli("Cedar release")
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertEqual(json.loads(pending.stdout)["results"], [])
        approved = self.cli(
            candidate_id, "--request-id", "review-1", operation="candidate-approve"
        )
        self.assertEqual(approved.returncode, 0, approved.stderr)
        ident = json.loads(approved.stdout)["memory_id"]
        recalled = self.cli("Cedar release")
        self.assertEqual(recalled.returncode, 0, recalled.stderr)
        row = json.loads(recalled.stdout)["results"][0]
        self.assertEqual(row["content"], content)
        self.assertEqual(row["citation"]["fact_id"], ident)
        self.assertEqual(row["native_hms_status"], "scored")
        replacement = "Cedar release | requirement | reviewed restore."
        corrected = self.cli(
            ident,
            replacement,
            "--source",
            "explicit-local-review",
            "--request-id",
            "correction-1",
            operation="correct",
        )
        self.assertEqual(corrected.returncode, 0, corrected.stderr)
        current = self.cli("Cedar release")
        self.assertEqual(current.returncode, 0, current.stderr)
        rows = json.loads(current.stdout)["results"]
        self.assertEqual([r["content"] for r in rows], [replacement])
        self.assertNotEqual(rows[0]["id"], ident)
        forgotten = self.cli(
            rows[0]["id"], "--request-id", "forget-1", operation="forget"
        )
        self.assertEqual(forgotten.returncode, 0, forgotten.stderr)
        final = self.cli("Cedar release")
        self.assertEqual(final.returncode, 0, final.stderr)
        self.assertEqual(json.loads(final.stdout)["results"], [])
