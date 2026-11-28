"""Path-free source admission accounting through real indexing and CLI."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from palimpsest.code_index import CodeIndex, ExclusionPolicyRefreshRequired
from palimpsest.store import Store

ROOT = Path(__file__).resolve().parents[1]


class SourceAdmissionCountsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "app.py").write_text("def admitted(): return 1\n")
        (self.repo / "binary-canary.dat").write_bytes(b"\0binary-canary")
        (self.repo / "encoding-canary.dat").write_bytes(b"\xffencoding-canary")
        (self.repo / "oversize-canary.txt").write_bytes(b"a" * 2_000_001)
        (self.repo / "symlink-canary.py").symlink_to("app.py")
        (self.repo / ".env.private").write_text("SENSITIVE_CANARY=never-read\n")
        for args in (
            ("init", "-q"),
            ("add", "."),
            (
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "fixture",
            ),
        ):
            subprocess.run(
                ["git", "-C", str(self.repo), *args], check=True, capture_output=True
            )
        self.index = CodeIndex(Store(self.root / "memory.sqlite3"))

    def test_real_index_refresh_status_and_cli_report_fixed_reason_counts(self):
        expected = {"unreadable_or_oversize": 2, "unsafe_text": 2}
        for _ in range(2):
            result = self.index.index_repository(str(self.repo))
            coverage = result["coverage"]
            self.assertEqual(coverage.get("unavailable_path_counts"), expected)
            self.assertEqual(coverage["unavailable_path_count"], sum(expected.values()))
            self.assertEqual(coverage["indexed_path_count"], 1)
            self.assertEqual(coverage["excluded_path_counts"], {"environment_file": 1})
            self.assertTrue(coverage["partial"])
            status = self.index.status(str(self.repo))["exclusion_policy"]
            self.assertEqual(
                status["indexed_coverage"]["unavailable_path_counts"], expected
            )
            self.assertFalse(status["refresh_required"])
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/index_self.py"),
                "--repo",
                str(self.repo),
                "--db",
                str(self.root / "cli.sqlite3"),
                "--json",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        wire = json.loads(proc.stdout)
        self.assertEqual(wire["coverage"]["unavailable_path_counts"], expected)
        self.assertEqual(
            wire["status"]["exclusion_policy"]["indexed_coverage"][
                "unavailable_path_counts"
            ],
            expected,
        )
        serialized = json.dumps(wire["coverage"])
        for canary in (
            "binary-canary",
            "encoding-canary",
            "oversize-canary",
            "symlink-canary",
            "SENSITIVE_CANARY",
            ".env.private",
        ):
            self.assertNotIn(canary, serialized)

    def test_malformed_persisted_counts_fail_closed_without_echoing_labels(self):
        self.index.index_repository(str(self.repo))
        with self.index._conn(write=False) as db:
            row = db.execute(
                "SELECT repository_id,snapshot FROM code_upstream_backends"
            ).fetchone()
            rid, original = row["repository_id"], json.loads(row["snapshot"])
        invalid = (
            None,
            [],
            {"unsafe_text": True},
            {"unsafe_text": -1},
            {"unsafe_text": 3},
            {"PRIVATE_LABEL_CANARY": 4},
            {"unsafe_text": {"PRIVATE_VALUE_CANARY": 4}},
        )
        for counts in invalid:
            with self.subTest(counts=counts):
                snapshot = json.loads(json.dumps(original))
                snapshot["exclusion_policy"]["unavailable_path_counts"] = counts
                raw = json.dumps(snapshot)
                with self.index._conn() as db:
                    db.execute(
                        "UPDATE code_upstream_backends SET snapshot=? WHERE repository_id=?",
                        (raw, rid),
                    )
                for status in (
                    self.index.status(str(self.repo))["exclusion_policy"],
                    self.index._exclusion_policy_status(raw),
                ):
                    self.assertTrue(status["refresh_required"])
                    self.assertIsNone(status["indexed_coverage"])
                    self.assertNotIn("PRIVATE_", json.dumps(status))
                with self.assertRaises(ExclusionPolicyRefreshRequired):
                    self.index.symbol_search(
                        str(self.repo), qualified_name_prefix="admitted"
                    )

    def test_legacy_receipt_remains_readable_without_fabricating_reasons(self):
        self.index.index_repository(str(self.repo))
        with self.index._conn() as db:
            row = db.execute(
                "SELECT repository_id,snapshot FROM code_upstream_backends"
            ).fetchone()
            snapshot = json.loads(row["snapshot"])
            snapshot["exclusion_policy"].pop("unavailable_path_counts", None)
            raw = json.dumps(snapshot)
            db.execute(
                "UPDATE code_upstream_backends SET snapshot=? WHERE repository_id=?",
                (raw, row["repository_id"]),
            )
        for status in (
            self.index.status(str(self.repo))["exclusion_policy"],
            self.index._exclusion_policy_status(raw),
        ):
            self.assertFalse(status["refresh_required"])
            self.assertEqual(status["indexed_coverage"]["unavailable_path_count"], 4)
            self.assertNotIn("unavailable_path_counts", status["indexed_coverage"])
        result = self.index.symbol_search(
            str(self.repo), qualified_name_prefix="admitted"
        )
        self.assertEqual(
            [row["qualified_name"] for row in result["results"]], ["admitted"]
        )

    def test_refresh_recomputes_empty_counts_after_unavailable_paths_are_removed(self):
        self.index.index_repository(str(self.repo))
        for path in self.repo.glob("*canary*"):
            path.unlink()
        subprocess.run(
            ["git", "-C", str(self.repo), "add", "-u"], check=True, capture_output=True
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "remove",
            ],
            check=True,
            capture_output=True,
        )
        result = self.index.index_repository(str(self.repo))
        self.assertEqual(result["coverage"]["unavailable_path_counts"], {})
        self.assertEqual(result["coverage"]["unavailable_path_count"], 0)
        self.assertEqual(result["coverage"]["indexed_path_count"], 1)
        self.assertEqual(result["coverage"]["excluded_path_count"], 1)
        self.assertTrue(result["coverage"]["partial"])

    def test_authenticated_http_index_and_refresh_preserve_counts(self):
        from adapters.global_http import serve

        server = serve(self.root / "http.sqlite3", "127.0.0.1", 0, "fixture-credential")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/v1/dispatch"

        def call(operation, args, authenticated=True):
            headers = {"Content-Type": "application/json"}
            if authenticated:
                headers["Authorization"] = "Bearer fixture-credential"
            request = Request(
                url,
                data=json.dumps({"operation": operation, "args": args}).encode(),
                headers=headers,
            )
            with urlopen(request, timeout=10) as response:
                return json.loads(response.read())["result"]

        with self.assertRaises(HTTPError) as error:
            call("code_index_repository", {"path": str(self.repo)}, False)
        self.assertEqual(error.exception.code, 401)
        error.exception.close()
        for operation, args in (
            ("code_index_repository", {"path": str(self.repo)}),
            ("code_refresh", {"repository": str(self.repo)}),
        ):
            result = call(operation, args)
            self.assertEqual(
                result["coverage"]["unavailable_path_counts"],
                {"unreadable_or_oversize": 2, "unsafe_text": 2},
            )
        with self.assertRaises(HTTPError) as error:
            call("code_refresh", {"repository": str(self.repo), "namespace": "foreign"})
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    def test_real_mcp_discovery_index_and_refresh_preserve_counts(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def run():
            env = {
                key: os.environ[key]
                for key in ("LD_LIBRARY_PATH",)
                if key in os.environ
            }
            server = StdioServerParameters(
                command=sys.executable,
                args=[
                    str(ROOT / "adapters/palimpsest_mcp.py"),
                    "--db",
                    str(self.root / "mcp.sqlite3"),
                ],
                env=env,
            )
            async with stdio_client(server) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {tool.name for tool in (await session.list_tools()).tools}
                    for operation, args in (
                        ("code_index_repository", {"path": str(self.repo)}),
                        ("code_refresh", {"repository": str(self.repo)}),
                    ):
                        self.assertIn(operation, tools)
                        result = await session.call_tool(operation, args)
                        self.assertFalse(result.isError, result)
                        wire = json.loads(result.content[0].text)
                        self.assertEqual(
                            wire["coverage"]["unavailable_path_counts"],
                            {"unreadable_or_oversize": 2, "unsafe_text": 2},
                        )

        asyncio.run(asyncio.wait_for(run(), timeout=30))


if __name__ == "__main__":
    unittest.main()
