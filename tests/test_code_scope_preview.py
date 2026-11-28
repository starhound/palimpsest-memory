"""Read-only, bounded repository scope preview for issue #234."""

import asyncio
import importlib.util
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from palimpsest import cli
from palimpsest.code_index import CodeIndex
from palimpsest.service import Service
from tests.test_ingestion_snapshot_safety import IngestionSnapshotSafetyTests


class CodeScopePreviewTests(unittest.TestCase):
    setUp = IngestionSnapshotSafetyTests.setUp
    git = IngestionSnapshotSafetyTests.git
    commit = IngestionSnapshotSafetyTests.commit
    snapshot = IngestionSnapshotSafetyTests.snapshot

    def database_snapshot(self):
        with self.store.read_connection() as db:
            tables = [
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            return {
                table: [tuple(row) for row in db.execute(f'SELECT * FROM "{table}"')]
                for table in tables
            }

    def test_standalone_cli_does_not_create_database_or_parent_directory(self):
        import subprocess
        import sys
        from pathlib import Path

        database = Path(self.tmp.name) / "absent-preview-db" / "memory.sqlite3"
        result = subprocess.run(
            [sys.executable, "-m", "palimpsest.cli", "--db", str(database),
             "code_scope_preview", str(self.repo)],
            capture_output=True, text=True, timeout=15, check=True,
        )
        self.assertEqual(json.loads(result.stdout)["status"], "complete")
        self.assertFalse(database.parent.exists(), "preview must not bootstrap SQLite")

    def test_preview_ignores_ambient_git_repository(self):
        import os

        expected = self.git("rev-parse", "HEAD").strip()
        with patch.dict(os.environ, {"GIT_DIR": "/nonexistent/foreign-repository"}):
            result = Service(self.store).dispatch(
                "code_scope_preview", {"path": str(self.repo)}
            )
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["revision"], expected)

    def test_metadata_faults_are_bounded_reaped_and_do_not_write(self):
        import signal
        import subprocess
        from pathlib import Path

        service = Service(self.store)
        before = self.database_snapshot()
        real_popen = subprocess.Popen
        for program in ("exec /bin/sleep 30", "printf '%020000d' 0; exec /bin/sleep 30"):
            children = []
            marker = Path(self.tmp.name) / "metadata-child-reached"
            marker.unlink(missing_ok=True)

            def spawn(_argv, **kwargs):
                self.assertNotIn("GIT_DIR", kwargs["env"])
                child = real_popen(
                    ["/bin/sh", "-c", ': > "$1"; ' + program, "fixture", str(marker)],
                    **kwargs,
                )
                children.append(child)
                return child

            with self.subTest(program=program), patch.object(
                CodeIndex, "SCOPE_PREVIEW_TIMEOUT", 0.5
            ), patch("palimpsest.git_inventory.subprocess.Popen", side_effect=spawn):
                result = service.dispatch("code_scope_preview", {"path": str(self.repo)})
            self.assertEqual(result["status"], "unavailable")
            self.assertTrue(marker.exists(), "faulting child must actually run")
            self.assertEqual(len(children), 1)
            self.assertEqual(children[0].poll(), -signal.SIGKILL)
            self.assertTrue(children[0].stdout.closed)
            self.assertEqual(self.database_snapshot(), before)

    def test_preview_is_read_only_aggregate_and_never_reads_excluded_secret(self):
        secret = self.repo / "private_token.py"
        secret.write_text("THIS_SECRET_MUST_NOT_BE_READ_OR_RETURNED\n")
        (self.repo / "notes.txt").write_text("unsupported extension")
        (self.repo / "large.py").write_bytes(b"x" * 2_000_001)
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "hidden.py").write_text("def hidden(): pass\n")
        (self.repo / "alias.py").symlink_to("app.py")
        self.git(
            "add",
            "-f",
            "private_token.py",
            "notes.txt",
            "large.py",
            "node_modules/hidden.py",
            "alias.py",
        )
        self.git(
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "scope fixture",
        )

        service = Service(self.store)
        before = self.snapshot()
        database_before = self.database_snapshot()
        db_before = self.store.read_connection
        with db_before() as db:
            audit_before = db.execute("SELECT count(*) FROM audit_events").fetchone()[0]
        read_paths = []
        real_read = service.code_index._read_source

        def observe_read(root, rel, *args, **kwargs):
            read_paths.append(rel)
            return real_read(root, rel, *args, **kwargs)

        with patch.object(service.code_index, "_read_source", side_effect=observe_read):
            result = service.dispatch("code_scope_preview", {"path": str(self.repo)})

        serialized = json.dumps(result)
        self.assertNotIn("private_token.py", serialized)
        self.assertNotIn("THIS_SECRET_MUST_NOT_BE_READ_OR_RETURNED", serialized)
        self.assertNotIn(str(self.repo), serialized)
        for path in (
            "private_token.py",
            "node_modules/hidden.py",
            "large.py",
            "notes.txt",
            "alias.py",
        ):
            self.assertNotIn(path, read_paths)
        self.assertIn("app.py", read_paths, "the eligible probe must actually execute")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["counts"]["excluded_by_reason"]["secret_path"], 1)
        self.assertEqual(
            result["counts"]["excluded_by_reason"]["excluded_directory"], 1
        )
        self.assertEqual(result["counts"]["unsupported_language"], 1)
        self.assertEqual(result["counts"]["file_outcomes"]["oversized"], 1)
        self.assertEqual(result["counts"]["file_outcomes"]["symlink"], 1)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database_snapshot(), database_before)
        # Success is not audited as a mutation, and no repository rows are created.
        with db_before() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM code_repositories").fetchone()[0], 0
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM audit_events").fetchone()[0],
                audit_before,
            )

    def test_preview_marks_files_beyond_probe_budget_unknown(self):
        (self.repo / "next.py").write_text("def next_file(): return 2\n")
        self.git("add", "next.py")
        result = Service(self.store).dispatch(
            "code_scope_preview", {"path": str(self.repo)}
        )
        self.assertEqual(result["status"], "complete")
        self.assertGreaterEqual(result["counts"]["eligible_by_language"], 2)

        with patch.object(CodeIndex, "SCOPE_PREVIEW_MAX_FILES", 1):
            partial = Service(self.store).dispatch(
                "code_scope_preview", {"path": str(self.repo)}
            )
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["reason"], "file_assessment_bounded")
        self.assertEqual(partial["counts"]["probed_files"], 1)
        self.assertGreaterEqual(partial["counts"]["unassessed_eligible"], 1)

        with patch.object(CodeIndex, "SCOPE_PREVIEW_MAX_BYTES", 1):
            byte_bounded = Service(self.store).dispatch(
                "code_scope_preview", {"path": str(self.repo)}
            )
        self.assertEqual(byte_bounded["status"], "partial")
        self.assertEqual(byte_bounded["reason"], "file_assessment_bounded")
        self.assertEqual(byte_bounded["counts"]["bytes_read"], 0)
        self.assertGreaterEqual(
            byte_bounded["counts"]["file_outcomes"]["uninspected_byte_budget"], 1
        )

    def test_inventory_failure_is_unknown_and_cli_parser_maps_operation(self):
        service = Service(self.store)
        before = self.snapshot()
        database_before = self.database_snapshot()
        with patch.object(CodeIndex, "MAX_TRACKED_BYTES", 1):
            result = service.dispatch("code_scope_preview", {"path": str(self.repo)})
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason"], "tracked_inventory_unavailable")
        self.assertIsNone(result["counts"]["tracked_paths"])
        self.assertIsNone(result["counts"]["eligible_by_language"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database_snapshot(), database_before)

        parsed = cli.build_parser().parse_args(["code_scope_preview", str(self.repo)])
        self.assertEqual(cli.payload_for(parsed), {"path": str(self.repo)})

    def test_cli_runs_actual_preview_without_repository_or_audit_writes(self):
        Service(self.store)
        database_before = self.database_snapshot()
        output = io.StringIO()
        with patch(
            "sys.argv",
            [
                "palimpsest",
                "--db",
                str(self.store._path),
                "code_scope_preview",
                str(self.repo),
            ],
        ), redirect_stdout(output):
            cli.main()
        report = json.loads(output.getvalue())
        self.assertEqual(report["version"], "code-scope-preview-v1")
        self.assertEqual(report["status"], "complete")
        self.assertNotIn(str(self.repo), output.getvalue())
        self.assertEqual(self.database_snapshot(), database_before)

    def test_later_index_revision_can_differ_from_stable_preview_revision(self):
        service = Service(self.store)
        before = self.database_snapshot()
        preview = service.dispatch("code_scope_preview", {"path": str(self.repo)})
        self.assertEqual(preview["status"], "complete")
        self.assertEqual(self.database_snapshot(), before)

        self.commit("def later_repository_revision():\n    return 2\n")
        indexed = service.dispatch("code_index_repository", {"path": str(self.repo)})
        self.assertNotEqual(preview["revision"], indexed["revision"])
        self.assertTrue(preview["revision_stable"])
        self.assertTrue(preview["inventory_complete"])

    def test_invalid_request_does_not_write_an_error_audit_or_echo_path(self):
        from contracts.operations import REGISTRY, ContractError

        service = Service(self.store)
        self.assertEqual(REGISTRY["code_scope_preview"].error_audit, "none")
        database_before = self.database_snapshot()
        with self.store.read_connection() as db:
            before = db.execute("SELECT count(*) FROM audit_events").fetchone()[0]
        private_path = "/private/customer-token-" + ("x" * 4100)
        for malformed in (None, private_path):
            with self.subTest(path_type=type(malformed).__name__):
                with self.assertRaises(ContractError):
                    service.dispatch("code_scope_preview", {"path": malformed})
                with self.store.read_connection() as db:
                    self.assertEqual(
                        db.execute("SELECT count(*) FROM audit_events").fetchone()[0],
                        before,
                    )
                    self.assertFalse(
                        db.execute(
                            "SELECT 1 FROM audit_events WHERE resource LIKE ?",
                            ("%customer-token-%",),
                        ).fetchone()
                    )
                    self.assertEqual(self.database_snapshot(), database_before)

    def test_actual_mcp_registered_tool_invokes_preview_read_only(self):
        if importlib.util.find_spec("mcp") is None:
            self.skipTest("MCP extra is not installed")
        from adapters import palimpsest_mcp
        from tests.test_search_pagination_transports import _payload

        service = Service(self.store)
        before = self.snapshot()
        database_before = self.database_snapshot()
        with self.store.read_connection() as db:
            audit_before = db.execute("SELECT count(*) FROM audit_events").fetchone()[0]
        with patch.object(palimpsest_mcp, "get_service", return_value=service):
            report = _payload(
                asyncio.run(
                    palimpsest_mcp.mcp.call_tool(
                        "code_scope_preview", {"path": str(self.repo)}
                    )
                )
            )
        self.assertEqual(report["version"], "code-scope-preview-v1")
        self.assertEqual(report["status"], "complete")
        self.assertNotIn(str(self.repo), json.dumps(report))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.database_snapshot(), database_before)
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM audit_events").fetchone()[0],
                audit_before,
            )

    def test_preview_reports_revision_disagreement_without_completeness_claim(self):
        from palimpsest.git_inventory import tracked_paths

        real_inventory = tracked_paths

        def advance_after_inventory(root, *args, **kwargs):
            paths = real_inventory(root, *args, **kwargs)
            self.commit("def changed_after_preview_inventory():\n    return 2\n")
            return paths

        with patch(
            "palimpsest.git_inventory.tracked_paths",
            side_effect=advance_after_inventory,
        ):
            result = Service(self.store).dispatch(
                "code_scope_preview", {"path": str(self.repo)}
            )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["reason"], "repository_revision_changed")
        self.assertFalse(result["inventory_complete"])
        self.assertFalse(result["revision_stable"])


if __name__ == "__main__":
    unittest.main()
