"""Observed interior gaps are evidence, not a complete episode certificate."""

import json
import tempfile
import threading
import unittest
from pathlib import Path

from adapters.global_http import serve
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class SequenceGapTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)

    def test_reviewed_http_episode_reports_gap_before_display_limit(self):
        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-gap-token",
            agent="reviewer",
            deployment="fixture",
            workspace="global",
        )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:

            def later():
                return RemoteClient(
                    f"http://127.0.0.1:{server.server_port}",
                    "synthetic-gap-token",
                    Identity("reviewer", "fixture", "global"),
                )

            ids = []
            for position, action in ((1, "Review backup"), (3, "Review restore")):
                content = f"Cedar | step:{position} | {action}"
                receipt = later()._request(
                    "ingest_turn",
                    {
                        "conversation_id": "gap-task",
                        "session_id": "capture",
                        "turn_id": str(position),
                        "content": "Remember that " + content,
                        "request_id": f"capture-{position}",
                    },
                )
                pending = later()._request(
                    "candidate_inspect", {"id": receipt["candidate_id"]}
                )
                self.assertEqual(pending["content"], content)
                self.assertEqual(pending["status"], "pending")
                if not ids:
                    self.assertEqual(
                        later().bsc_sequence_recall("Cedar")["results"], []
                    )
                approved = later()._request(
                    "candidate_approve",
                    {
                        "id": receipt["candidate_id"],
                        "request_id": f"review-{position}",
                    },
                )
                ids.append(approved["memory_id"])
            packet = later().bsc_sequence_recall("Cedar", limit=1)
            self.assertEqual(len(packet["results"]), 1)
            self.assertEqual(packet.get("observed_positions"), [1, 3])
            self.assertEqual(packet.get("missing_interior_positions"), [2])
            self.assertFalse(packet["complete_sequence"])
            self.assertFalse(packet["exhaustive"])
            self.assertEqual(packet["results"][0]["citation"]["fact_id"], ids[0])
            self.observations = {
                "observed_positions": packet["observed_positions"],
                "missing_interior_positions": packet["missing_interior_positions"],
                "display_limit": 1,
                "returned_rows": len(packet["results"]),
            }
            later()._request("forget", {"id": ids[1], "request_id": "forget-step3"})
            remaining = later().bsc_sequence_recall("Cedar")
            self.assertEqual(remaining["observed_positions"], [1])
            self.assertEqual(remaining["missing_interior_positions"], [])
            self.assertFalse(remaining["complete_sequence"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_direct_service_empty_single_and_bounded_endpoints(self):
        for packet in (
            self.store.bsc_sequence_recall("Cedar"),
            self.service.dispatch("bsc_sequence_recall", {"episode": "Cedar"}),
        ):
            self.assertEqual(packet["observed_positions"], [])
            self.assertEqual(packet["missing_interior_positions"], [])
        remember_verified(self.store, "Cedar | step:7 | Review backup", "fixture")
        packet = self.store.bsc_sequence_recall("Cedar")
        self.assertEqual(packet["observed_positions"], [7])
        self.assertEqual(packet["missing_interior_positions"], [])
        remember_verified(self.store, "Cedar | step:255 | Review restore", "fixture")
        for packet in (
            self.store.bsc_sequence_recall("Cedar", limit=1),
            self.service.dispatch(
                "bsc_sequence_recall", {"episode": "Cedar", "limit": 1}
            ),
        ):
            self.assertEqual(packet["observed_positions"], [7, 255])
            self.assertEqual(packet["missing_interior_positions"], list(range(8, 255)))
            self.assertFalse(packet["complete_sequence"])

    def test_ambiguity_and_duplicate_positions_preserve_all_evidence(self):
        for value in ("Review backup", "Review restore"):
            remember_verified(self.store, "Cedar | step:0 | " + value, "fixture")
        remember_verified(self.store, "Cedar | step:2 | Finish review", "fixture")
        packet = self.store.bsc_sequence_recall("Cedar")
        self.assertEqual(len(packet["results"]), 3)
        self.assertEqual(packet["observed_positions"], [0, 2])
        self.assertEqual(packet["missing_interior_positions"], [1])
        self.assertEqual(packet["ambiguous_positions"], [0])

    def test_excluded_sources_cannot_fill_gap_or_extend_span(self):
        for position in (1, 3):
            remember_verified(
                self.store, f"Cedar | step:{position} | Review backup", "fixture"
            )
        remember_verified(
            self.store,
            "Cedar | step:2 | Private",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        remember_verified(
            self.store,
            "Cedar | step:9 | Operational",
            "fixture",
            category="operational",
        )
        remember_verified(self.store, "cedar | step:2 | Wrong case", "fixture")
        self.store.remember("Cedar | step:2 | Legacy", "fixture")
        packet = self.store.bsc_sequence_recall(
            "Cedar", prefetch=True, principal=Identity("reader", "fixture", "global")
        )
        self.assertEqual(packet["observed_positions"], [1, 3])
        self.assertEqual(packet["missing_interior_positions"], [2])
        foreign = Store(self.path, namespace="foreign", initialize=False)
        self.assertEqual(foreign.bsc_sequence_recall("Cedar")["observed_positions"], [])

    def test_read_only_projection_restart_and_late_forget_recompute_gap(self):
        from unittest.mock import patch

        from palimpsest import holographic

        facts = [
            remember_verified(
                self.store, f"Cedar | step:{p} | Review backup", "fixture"
            )
            for p in (1, 2, 3)
        ]
        self.store.bsc_rebuild([r["id"] for r in facts])
        fresh = Store(self.path, read_only=True, initialize=False)
        before = self.path.read_bytes()
        self.assertEqual(
            fresh.bsc_sequence_recall("Cedar")["missing_interior_positions"], []
        )
        self.assertEqual(self.path.read_bytes(), before)
        original = holographic.unpermute
        changed = False

        def forget_once(*args):
            nonlocal changed
            if not changed:
                changed = True
                self.store.forget(facts[1]["id"])
            return original(*args)

        with patch.object(holographic, "unpermute", side_effect=forget_once):
            packet = self.store.bsc_sequence_recall("Cedar")
        self.assertTrue(changed)
        self.assertEqual(packet["observed_positions"], [1, 3])
        self.assertEqual(packet["missing_interior_positions"], [2])

    def test_expired_middle_source_becomes_observed_interior_gap(self):
        from unittest.mock import patch

        facts = [
            remember_verified(
                self.store, f"Cedar | step:{p} | Review backup", "fixture"
            )
            for p in (1, 2, 3)
        ]
        self.service.research.set_retention(facts[1]["id"], "2030-01-01T00:00:00Z")
        self.store.bsc_rebuild([r["id"] for r in facts])
        self.assertEqual(
            self.store.bsc_sequence_recall("Cedar")["missing_interior_positions"], []
        )
        with patch.object(self.store, "_now", return_value="2031-01-01T00:00:00Z"):
            packet = self.store.bsc_sequence_recall("Cedar")
        self.assertEqual(packet["observed_positions"], [1, 3])
        self.assertEqual(packet["missing_interior_positions"], [2])

    def test_real_stdio_mcp_preserves_gap_evidence(self):
        import asyncio
        import os
        import sys

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        for position in (1, 3):
            remember_verified(
                self.store, f"Cedar | step:{position} | Review backup", "fixture"
            )

        async def exercise():
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    str(Path(__file__).parents[1] / "adapters/palimpsest_mcp.py"),
                    "--db",
                    str(self.path),
                ],
                env={k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ},
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tool = next(
                        t
                        for t in (await session.list_tools()).tools
                        if t.name == "memory_bsc_sequence_recall"
                    )
                    self.assertTrue(tool.annotations.readOnlyHint)
                    response = await session.call_tool(
                        tool.name, {"episode": "Cedar", "limit": 1}
                    )
                    self.assertFalse(response.isError)
                    packet = json.loads(response.content[0].text)
                    self.assertEqual(packet["observed_positions"], [1, 3])
                    self.assertEqual(packet["missing_interior_positions"], [2])
                    self.assertEqual(len(packet["results"]), 1)
                    self.assertFalse(packet["complete_sequence"])

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))
