"""Public explicit-index cache admission, never production ingestion."""

import importlib.metadata
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from palimpsest.store import Store


class ParserCacheIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "app.js").write_text("function greet(name) { return name; }\n")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )
        self.store = Store(Path(self.tmp.name) / "engine.db")
        self.service = Service(self.store)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], text=True
        ).strip()

    def index(self):
        return self.service.dispatch("code_index_repository", {"path": str(self.repo)})

    def test_deep_parse_outcome_metadata_refuses_without_propagating_recursion(self):
        from palimpsest.parser_identity import read_file_outcomes

        nested = "[" * 1500 + "0" + "]" * 1500
        snapshot = (
            '{"version":"parser-cache-v1","parse_outcomes":' + nested + '}'
        )
        self.assertEqual(
            read_file_outcomes({"backend": "native", "snapshot": snapshot}), {}
        )

    def test_changed_grammar_package_reextracts_unchanged_source_through_service(self):
        first = self.index()
        memory = self.store.remember("Synthetic greet source review", "fixture")
        self.service.code_index.link_memory(
            memory["id"], str(self.repo), "app.js", 1, first["revision"]
        )
        links_before = self.service.code_index.code_memory_links(memory["id"])
        evidence = self.service.dispatch("code_evidence", {"name": "greet"})["results"]
        self.assertTrue(evidence["results"])
        original = importlib.metadata.version

        def upgraded(name):
            value = original(name)
            return (
                value + ".fixture-upgrade"
                if name == "tree-sitter-javascript"
                else value
            )

        with patch("importlib.metadata.version", side_effect=upgraded):
            changed = self.index()
            repeated = self.index()
        self.assertEqual(
            changed["files_indexed"],
            1,
            "unchanged bytes must be re-extracted after a grammar upgrade",
        )
        self.assertEqual(repeated["files_indexed"], 0)
        self.assertEqual(repeated["files_skipped"], 1)
        self.assertEqual(changed["revision"], first["revision"])
        self.assertEqual(
            self.service.code_index.code_memory_links(memory["id"]), links_before
        )
        self.assertEqual(links_before[0]["revision"], first["revision"])
        self.assertEqual(evidence["indexed_revision"], first["revision"])
        self.assertTrue(evidence["results"][0]["grounded"])
        self.assertEqual(
            self.service.dispatch("code_evidence", {"name": "greet"})["results"][
                "indexed_revision"
            ],
            first["revision"],
        )

    def test_package_identity_drift_during_extraction_refuses_atomic_public_write(self):
        from palimpsest.code_index import CodeIndex

        original_version = importlib.metadata.version
        original_extract = CodeIndex._extract_text_language_with_outcome
        drifted = False

        def version(name):
            value = original_version(name)
            return (
                value + ".late"
                if drifted and name == "tree-sitter-javascript"
                else value
            )

        def extract(index, *args):
            nonlocal drifted
            result = original_extract(index, *args)
            drifted = True
            return result

        with (
            patch("importlib.metadata.version", side_effect=version),
            patch.object(CodeIndex, "_extract_text_language_with_outcome", extract),
        ):
            with self.assertRaisesRegex(
                ValueError, "parser identity changed during indexing"
            ):
                self.index()
        with self.store.read_connection() as db:
            for table in (
                "code_repositories",
                "code_files",
                "code_symbols",
                "code_edges",
                "code_upstream_backends",
            ):
                self.assertEqual(
                    db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0
                )

    def test_intervening_index_cannot_reuse_a_manifest_from_an_older_snapshot(self):
        from palimpsest.code_index import CodeIndex

        self.index()
        original_tracked = CodeIndex._tracked_inventory
        original_version = importlib.metadata.version
        entered = False

        def upgraded(name):
            value = original_version(name)
            return value + ".intervening" if name == "tree-sitter-javascript" else value

        def tracked(index, root, budget=None):
            nonlocal entered
            if not entered:
                entered = True
                with patch("importlib.metadata.version", side_effect=upgraded):
                    self.assertEqual(self.index()["files_indexed"], 1)
            return original_tracked(index, root, budget=budget)

        with patch.object(CodeIndex, "_tracked_inventory", tracked):
            self.assertEqual(
                self.index()["files_indexed"],
                1,
                "manifest and cached rows must come from the same transaction",
            )
        self.assertEqual(self.index()["files_skipped"], 1)

    def test_unversioned_parser_refuses_instead_of_caching_an_unknown_binary(self):
        original = importlib.metadata.version

        def missing(name):
            if name == "tree-sitter-javascript":
                raise importlib.metadata.PackageNotFoundError(name)
            return original(name)

        with patch("importlib.metadata.version", side_effect=missing):
            with self.assertRaisesRegex(
                ValueError, "unidentifiable installed parser package"
            ):
                self.index()
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM code_files").fetchone()[0], 0
            )

    def test_extractor_change_and_legacy_manifest_need_explicit_refresh(self):
        from palimpsest import parser_identity

        self.index()
        with patch.object(parser_identity, "EXTRACTOR_VERSION", "fixture-extractor-v2"):
            self.assertEqual(self.index()["files_indexed"], 1)
            self.assertEqual(self.index()["files_skipped"], 1)
        with self.store.unit_of_work() as db:
            db.execute(
                "UPDATE code_upstream_backends SET snapshot='legacy-unversioned'"
            )
        # Ordinary reads do not migrate/re-extract a stored index.
        self.assertEqual(
            self.service.dispatch("code_index_status", {"path": str(self.repo)})[
                "file_count"
            ],
            1,
        )
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute("SELECT snapshot FROM code_upstream_backends").fetchone()[0],
                "legacy-unversioned",
            )
        self.assertEqual(self.index()["files_indexed"], 1)
        self.assertEqual(self.index()["files_skipped"], 1)

    def test_failed_refresh_preserves_previous_snapshot_and_symbols(self):
        from palimpsest import parser_identity
        from palimpsest.code_index import CodeIndex

        self.index()

        def rows():
            with self.store.read_connection() as db:
                return {
                    table: [tuple(row) for row in db.execute("SELECT * FROM " + table)]
                    for table in (
                        "code_repositories",
                        "code_files",
                        "code_symbols",
                        "code_edges",
                        "code_upstream_backends",
                    )
                }

        before = rows()
        with (
            patch.object(parser_identity, "EXTRACTOR_VERSION", "fixture-extractor-v2"),
            patch.object(
                CodeIndex,
                "_extract_text_language_with_outcome",
                side_effect=ValueError("fixture extraction refused"),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "fixture extraction refused"):
                self.index()
        self.assertEqual(rows(), before)
        self.assertEqual(self.index()["files_skipped"], 1)

    def test_missing_optional_packages_and_malformed_manifests_do_not_certify_reuse(
        self,
    ):
        from palimpsest.parser_identity import fingerprint, read_snapshot

        self.assertEqual(read_snapshot(None), ({}, None))
        malformed = {
            "backend": "native",
            "version": "native-ast-v1",
            "snapshot": '{"version":"parser-cache-v1","fingerprints":{"javascript:.js":"not-a-digest"}}',
        }
        self.assertEqual(read_snapshot(malformed), ({}, malformed))
        installed = fingerprint("javascript", "app.js")
        with patch("importlib.util.find_spec", return_value=None):
            missing = fingerprint("javascript", "app.js")
            self.assertEqual(missing, fingerprint("javascript", "app.js"))
        self.assertNotEqual(missing, installed)
        self.assertNotEqual(
            fingerprint("typescript", "app.tsx"), fingerprint("typescript", "app.ts")
        )

    def test_authenticated_http_explicit_index_refresh_and_unauthenticated_refusal(
        self,
    ):
        import json
        import threading
        import urllib.error
        import urllib.request

        from adapters.global_http import serve
        from palimpsest import parser_identity

        server = serve(
            Path(self.tmp.name) / "http.db", "127.0.0.1", 0, "synthetic-parser-token"
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        origin = "http://127.0.0.1:" + str(server.server_port)

        def call(token):
            request = urllib.request.Request(
                origin + "/v1/dispatch",
                data=json.dumps(
                    {
                        "operation": "code_index_repository",
                        "args": {"path": str(self.repo)},
                    }
                ).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + token,
                },
            )
            try:
                response = urllib.request.urlopen(request, timeout=5)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                return response.status, json.load(response)

        self.assertEqual(call("wrong-synthetic-token")[0], 401)
        status, first = call("synthetic-parser-token")
        self.assertEqual(status, 200)
        self.assertEqual(first["result"]["files_indexed"], 1)
        with patch.object(parser_identity, "EXTRACTOR_VERSION", "fixture-http-v2"):
            self.assertEqual(
                call("synthetic-parser-token")[1]["result"]["files_indexed"], 1
            )
            self.assertEqual(
                call("synthetic-parser-token")[1]["result"]["files_skipped"], 1
            )
