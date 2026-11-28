"""Execute default retrieval with no backend/provider/BSC environment switches."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class DefaultBscRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        runtime = {
            key: os.environ[key]
            for key in ("PATH", "LD_LIBRARY_PATH", "SYSTEMROOT")
            if key in os.environ
        }
        env = patch.dict(os.environ, runtime, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(self.tmp.name) / "memory.sqlite3"
        self.store = Store(self.path)
        self.service = Service(self.store)
        self.fact = remember_verified(
            self.store, "Cedar backup uses encrypted snapshots", "fixture"
        )

    def assert_native(self, result):
        row = result["results"][0]
        self.assertEqual(row["id"], self.fact["id"])
        self.assertEqual(row["native_hms_version"], "native-hms-v1")
        self.assertEqual(row["native_hms_status"], "scored")
        self.assertEqual(row["bsc_dimensions"], 8192)
        self.assertIsInstance(row["bsc_similarity"], float)

    def test_unconfigured_service_scores_bsc_without_persistent_projection(self):
        self.assertIsNone(self.service.research.vector_provider)
        self.assert_native(
            self.service.dispatch("search_hybrid", {"query": "Cedar backup"})
        )
        self.assertEqual(
            self.service.dispatch(
                "search_hybrid", {"query": "xylophonic-neutrino-absent"}
            )["results"],
            [],
        )
        with self.store._connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT name FROM sqlite_master WHERE name='native_bsc_projection'"
                ).fetchone()
            )

    def test_mcp_tool_returns_executed_native_scores_with_default_service(self):
        try:
            from adapters import palimpsest_mcp as adapter
        except ModuleNotFoundError as exc:
            if exc.name != "mcp":
                raise
            self.skipTest("MCP extra is installed in the adapter job")

        async def exercise():
            with patch.object(adapter, "get_service", return_value=self.service):
                return await adapter.mcp.call_tool(
                    "memory_search_hybrid", {"query": "Cedar backup"}
                )

        result = asyncio.run(exercise())
        # FastMCP returns content blocks plus structured content on supported versions.
        blocks = result[0] if isinstance(result, tuple) else result
        text = "".join(block.text for block in blocks if hasattr(block, "text"))
        self.assert_native(json.loads(text))

    def test_plain_cli_search_stays_lexical_and_does_not_claim_native_scoring(self):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(self.path),
                "search",
                "Cedar backup",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        row = json.loads(result.stdout)["results"][0]
        self.assertEqual(row["id"], self.fact["id"])
        self.assertNotIn("native_hms_status", row)
        self.assertNotIn("bsc_similarity", row)
