"""Rollback checks execute a pinned old reader only on disposable copies."""
import hashlib
import io
import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from palimpsest import recovery_drill
from palimpsest.knowledge_sources import KnowledgeSources
from palimpsest.service import Service
from palimpsest.store import Store

# The pinned rollback reader lives in historical upstream ancestry. A public
# source-only snapshot ships a single squashed commit, so the object is absent
# unless the CI workflow has fetched it (see .github/workflows/pull-request.yml
# "Fetch the pinned rollback reader source"). Probe locally and report the
# absence explicitly instead of asserting on an unrelated "unknown" result.
READER_UNAVAILABLE = (
    "pinned rollback reader commit %s is not present in this source-only "
    "snapshot (fetch it from upstream history to exercise the real reader)"
    % recovery_drill.ROLLBACK_READER_COMMIT
)


def pinned_reader_available(repository=None):
    """True when the pinned reader commit can be archived from this checkout."""
    checkout = Path(repository) if repository else Path(__file__).resolve().parents[1]
    try:
        probe = subprocess.run(
            ["git", "-C", str(checkout), "cat-file", "-e",
             recovery_drill.ROLLBACK_READER_COMMIT + "^{commit}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except OSError:
        return False
    return probe.returncode == 0


class RollbackCompatibilityTests(unittest.TestCase):
    def require_pinned_reader(self):
        if not pinned_reader_available():
            self.skipTest(READER_UNAVAILABLE)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "authority.sqlite3"
        self.backup = self.root / "backup.sqlite3"
        self.evidence = self.root / "evidence.json"
        Store(self.db).remember("sensitive rollback fixture phrase", "test")
        with closing(sqlite3.connect(self.db)) as conn:
            self.database_id = conn.execute(
                "SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]

    def rollback_check(self, *args, **kwargs):
        temporary_roots = []
        create_temp = tempfile.mkdtemp

        def tracked_mkdtemp(suffix=None, prefix=None, dir=None):
            path = Path(
                create_temp(
                    suffix=suffix or "",
                    prefix=prefix or "tmp",
                    dir=dir or self.root,
                )
            )
            temporary_roots.append(path)
            return str(path)

        with patch("palimpsest.recovery_drill.tempfile.mkdtemp", tracked_mkdtemp):
            result = recovery_drill.rollback_check(*args, **kwargs)
        self.assertTrue(temporary_roots)
        self.assertTrue(all(not path.exists() for path in temporary_roots))
        return result

    def run_check(self):
        recovery_drill.backup(self.db, self.backup, self.evidence,
                              expected_database_id=self.database_id)
        before = (hashlib.sha256(self.backup.read_bytes()).hexdigest(),
                  hashlib.sha256(self.evidence.read_bytes()).hexdigest(),
                  hashlib.sha256(self.db.read_bytes()).hexdigest())
        result = self.rollback_check(
            self.backup, self.evidence, expected_database_id=self.database_id)
        after = (hashlib.sha256(self.backup.read_bytes()).hexdigest(),
                 hashlib.sha256(self.evidence.read_bytes()).hexdigest(),
                 hashlib.sha256(self.db.read_bytes()).hexdigest())
        self.assertEqual(before, after)
        self.assertTrue(result["inputs_unchanged"])
        rendered = json.dumps(result)
        self.assertNotIn("sensitive rollback fixture phrase", rendered)
        self.assertNotIn("binding", rendered)
        self.assertEqual(result["capture_key"]["state"], "absent")
        self.assertFalse(any(self.root.glob("palimpsest-rollback-*")))
        return result

    def test_pull_request_core_fetches_exact_pinned_reader_for_archive_probe(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/pull-request.yml").read_text()
        if "name: Fetch the pinned rollback reader source" not in workflow:
            # The public source-only snapshot deliberately omits the cross-history
            # fetch of the pinned reader (that commit belongs to pre-sanitization
            # private ancestry and no production URL is contacted), so this
            # workflow contract only applies to a downstream checkout that still
            # fetches it.
            self.skipTest("public snapshot intentionally omits the pinned reader fetch step")
        self.assertIn("name: Fetch the pinned rollback reader source", workflow)
        self.assertIn("ROLLBACK_READER_COMMIT: " + recovery_drill.ROLLBACK_READER_COMMIT,
                      workflow)
        self.assertIn('git fetch --no-tags origin "$ROLLBACK_READER_COMMIT"', workflow)

    def test_isolated_archive_trusts_only_the_exact_operator_selected_checkout(self):
        self.require_pinned_reader()
        import subprocess

        original = subprocess.run
        expected = "safe.directory=" + str(Path(__file__).resolve().parents[1])
        git_calls = []

        def require_checkout_trust(argv, *args, **kwargs):
            if argv[0] == "git" and "archive" in argv:
                git_calls.append(argv)
                if expected not in argv:
                    return subprocess.CompletedProcess(argv, 128, b"", b"dubious ownership")
            return original(argv, *args, **kwargs)

        with patch.object(recovery_drill.subprocess, "run", side_effect=require_checkout_trust):
            result = self.run_check()
        self.assertEqual(result["status"], "readable")
        self.assertEqual(len(git_calls), 1)
        self.assertIn(expected, git_calls[0])
        self.assertNotIn("safe.directory=*", git_calls[0])

    def test_isolated_python_child_uses_only_its_runtime_library_directory(self):
        self.require_pinned_reader()
        import subprocess
        import sys

        original = subprocess.run
        expected = str(Path(sys.base_prefix) / "lib")
        observed = []

        def require_runtime_library(argv, *args, **kwargs):
            if argv[0] == sys.executable:
                environment = kwargs.get("env", {})
                observed.append(environment)
                if environment.get("LD_LIBRARY_PATH") != expected:
                    return subprocess.CompletedProcess(argv, 127, b"", b"missing runtime library")
            return original(argv, *args, **kwargs)

        with patch.object(recovery_drill.subprocess, "run", side_effect=require_runtime_library):
            result = self.run_check()
        self.assertEqual(result["status"], "readable")
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["LD_LIBRARY_PATH"], expected)
        self.assertNotIn("PYTHONPATH", observed[0])
        self.assertNotIn("PALIMPSEST_TOKEN", observed[0])

    def test_reader_import_failure_is_unknown_not_schema_incompatibility(self):
        import subprocess
        import sys

        original = subprocess.run

        def missing_runtime_dependency(argv, *args, **kwargs):
            if argv[0] == sys.executable:
                argv = list(argv)
                self.assertIn(' from palimpsest.store import Store', argv[3])
                argv[3] = argv[3].replace(' from palimpsest.store import Store',
                                         " raise ImportError('synthetic missing runtime dependency')")
            return original(argv, *args, **kwargs)

        with patch.object(recovery_drill.subprocess, "run", side_effect=missing_runtime_dependency):
            result = self.run_check()
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["rollback_supported"])

    def test_pinned_reader_reads_compatible_snapshot(self):
        self.require_pinned_reader()
        result = self.run_check()
        self.assertEqual(result["status"], "readable")
        self.assertTrue(result["rollback_supported"])
        self.assertEqual(result["old_reader_memory_count"], 1)
        self.assertEqual(result["reader_commit"], recovery_drill.ROLLBACK_READER_COMMIT)

    def test_actual_old_reader_refuses_feature_checkpoint_pair(self):
        self.require_pinned_reader()
        KnowledgeSources(Store(self.db)).initialize()
        result = self.run_check()
        self.assertEqual(result["status"], "refused")
        self.assertFalse(result["rollback_supported"])

    def test_actual_old_reader_refuses_additive_core_schema_without_rewriting_candidate(self):
        self.require_pinned_reader()
        # A nullable future column is additive at SQLite's DDL level, but its
        # layout is outside the exact old Store schema understood by the pinned
        # v0.12.1 reader. Probe the restored copy and preserve the source bytes.
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("ALTER TABLE memories ADD COLUMN future_annotation TEXT")
        before = self.db.read_bytes()
        result = self.run_check()
        self.assertEqual(result["status"], "refused")
        self.assertFalse(result["rollback_supported"])
        self.assertEqual(self.db.read_bytes(), before)

    def test_actual_old_reader_refuses_incompatible_core_migration_without_downgrade(self):
        self.require_pinned_reader()
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("ALTER TABLE memories ADD COLUMN required_future TEXT NOT NULL DEFAULT 'v2'")
            connection.execute("UPDATE schema_meta SET value='future-core-migration' WHERE key='migration_id'")
        before = self.db.read_bytes()
        result = self.run_check()
        self.assertEqual(result["status"], "refused")
        self.assertFalse(result["rollback_supported"])
        self.assertEqual(self.db.read_bytes(), before)

    def test_missing_pinned_reader_is_unknown_and_cli_refusal_is_sanitized(self):
        self.backup = self.root / "backup.sqlite3"
        self.evidence = self.root / "evidence.json"
        recovery_drill.backup(self.db, self.backup, self.evidence,
                              expected_database_id=self.database_id)
        unknown = self.rollback_check(
            self.backup, self.evidence, expected_database_id=self.database_id,
            repository=self.root / "no-git-checkout")
        self.assertEqual(unknown["status"], "unknown")
        self.assertFalse(unknown["rollback_supported"])

        with self.subTest(phase="pinned-reader-cli-refusal"):
            if not pinned_reader_available():
                self.skipTest(READER_UNAVAILABLE)
            KnowledgeSources(Store(self.db)).initialize()
            # Produce an artifact containing the feature schema for the actual old
            # reader refusal; retain a fresh unique destination/evidence pair.
            self.backup.unlink()
            self.evidence.unlink()
            recovery_drill.backup(self.db, self.backup, self.evidence,
                                  expected_database_id=self.database_id)
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                status = recovery_drill.main([
                    "rollback-check", str(self.backup), "--evidence", str(self.evidence),
                    "--expected-database-id", self.database_id])
            self.assertEqual(status, 2)
            rendered = stdout.getvalue()
            self.assertIn('"status":"refused"', rendered)
            self.assertNotIn("sensitive rollback fixture phrase", rendered)

    def test_required_capture_key_is_only_reported_as_included(self):
        service = Service(Store(self.db, namespace="synthetic", workspace="w"))
        service.dispatch("ingest_turn", {
            "conversation_id": "c", "session_id": "s", "turn_id": "t",
            "content": "remember password=rollback-fixture-secret"})
        with closing(sqlite3.connect(self.db)) as conn:
            identity = conn.execute(
                "SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
        report = recovery_drill.backup(self.db, self.backup, self.evidence,
                                       expected_database_id=identity)
        result = self.rollback_check(
            self.backup, self.evidence, expected_database_id=identity)
        rendered = json.dumps(result)
        self.assertEqual(result["capture_key"]["state"], "included")
        self.assertNotIn("binding", rendered)
        self.assertNotIn("rollback-fixture-secret", rendered)
        self.assertEqual(report["capture_key"]["state"], "included")

    def test_required_attribution_key_is_only_reported_as_included(self):
        self.require_pinned_reader()
        store = Store(self.db, namespace="synthetic", workspace="w")
        fact = store.remember(
            "Cedar rollback phrase", "synthetic", t_valid="2000-01-01T00:00:00Z"
        )
        store.provenance_repair(
            fact["id"], user_confirmed=True, source_ref="synthetic evidence"
        )
        Service(store).improvements.retrieval_attribution("Cedar rollback phrase")
        with closing(sqlite3.connect(self.db)) as conn:
            identity = conn.execute(
                "SELECT value FROM schema_meta WHERE key='database_id'"
            ).fetchone()[0]

        report = recovery_drill.backup(
            self.db, self.backup, self.evidence, expected_database_id=identity
        )
        result = self.rollback_check(
            self.backup, self.evidence, expected_database_id=identity
        )

        self.assertEqual(report["attribution_key"]["state"], "included")
        self.assertEqual(result["status"], "readable")
        self.assertEqual(result["attribution_key"]["state"], "included")
        rendered = json.dumps(result)
        self.assertNotIn("Cedar rollback phrase", rendered)
        self.assertNotIn("binding", rendered)
        self.assertTrue(result["inputs_unchanged"])
        self.assertFalse(any(self.root.glob("palimpsest-rollback-*")))

    def test_malformed_or_exit_mismatched_old_reader_reply_is_unknown(self):
        recovery_drill.backup(
            self.db, self.backup, self.evidence,
            expected_database_id=self.database_id,
        )
        actual_run = subprocess.run
        cases = (
            (2, b'{"state":"readable","memory_count":1}'),
            (0, b'[]'),
        )
        for returncode, stdout in cases:
            with self.subTest(returncode=returncode, stdout=stdout):
                def run(
                    command,
                    *args,
                    _returncode=returncode,
                    _payload=stdout,
                    **kwargs,
                ):
                    if command[0] == "git":
                        return actual_run(command, *args, **kwargs)
                    return subprocess.CompletedProcess(
                        command, _returncode, _payload, b""
                    )

                with patch("palimpsest.recovery_drill.subprocess.run", side_effect=run):
                    result = self.rollback_check(
                        self.backup,
                        self.evidence,
                        expected_database_id=self.database_id,
                    )
                self.assertEqual(result["status"], "unknown")
                self.assertFalse(result["rollback_supported"])

    def test_backup_manifest_and_key_changes_after_probe_force_unknown(self):
        self.require_pinned_reader()
        Service(Store(self.db, namespace="synthetic", workspace="w")).dispatch("ingest_turn", {
            "conversation_id": "rollback-change", "session_id": "s", "turn_id": "t",
            "content": "synthetic keyed rollback fixture",
        })
        targets = ("backup", "evidence", "capture-key")
        for target in targets:
            with self.subTest(target=target):
                backup = self.root / f"{target}-backup.sqlite3"
                evidence = self.root / f"{target}-evidence.json"
                recovery_drill.backup(self.db, backup, evidence,
                                      expected_database_id=self.database_id)
                actual_run = subprocess.run

                def run(command, *args, **kwargs):
                    result = actual_run(command, *args, **kwargs)
                    if command[0] != "git":
                        changed = {
                            "backup": backup,
                            "evidence": evidence,
                            "capture-key": Path(str(backup) + recovery_drill.CAPTURE_KEY),
                        }[target]
                        if target == "backup":
                            with changed.open("ab") as stream:
                                stream.write(b"x")
                        elif target == "evidence":
                            with changed.open("ab") as stream:
                                stream.write(b" ")
                        else:
                            changed.write_bytes(b"k" * 32)
                    return result

                with patch("palimpsest.recovery_drill.subprocess.run", side_effect=run):
                    result = self.rollback_check(
                        backup, evidence, expected_database_id=self.database_id,
                    )
                self.assertEqual(result["status"], "unknown")
                self.assertFalse(result["rollback_supported"])
                self.assertFalse(result["inputs_unchanged"])
