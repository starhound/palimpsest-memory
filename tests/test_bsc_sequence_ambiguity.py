"""Repeated cited evidence is not a second literal episode action."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class SequenceAmbiguityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)

    def test_reviewed_http_correction_to_same_action_clears_false_ambiguity(self):
        import threading

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity

        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-step-review-token",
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
                    "synthetic-step-review-token",
                    Identity("reviewer", "fixture", "global"),
                )

            ids = []
            for index, value in enumerate(("Review backup", "Review restore")):
                receipt = later()._request(
                    "ingest_turn",
                    {
                        "conversation_id": "episode-task",
                        "session_id": "capture",
                        "turn_id": str(index),
                        "content": "Remember that Cedar | step:1 | " + value,
                        "request_id": "capture-step-" + str(index),
                    },
                )
                pending = later()._request(
                    "candidate_inspect", {"id": receipt["candidate_id"]}
                )
                self.assertEqual(pending["status"], "pending")
                self.assertEqual(pending["content"], "Cedar | step:1 | " + value)
                approved = later()._request(
                    "candidate_approve",
                    {
                        "id": receipt["candidate_id"],
                        "request_id": "review-step-" + str(index),
                    },
                )
                ids.append(approved["memory_id"])
            before = later().bsc_sequence_recall("Cedar", limit=1)
            self.assertEqual(before["ambiguous_positions"], [1])
            self.assertEqual(len(before["results"]), 1)
            corrected = later()._request(
                "correct",
                {
                    "id": ids[1],
                    "content": "Cedar | step:1 | Review backup",
                    "source": "explicit-step-review",
                    "request_id": "align-step",
                },
            )
            self.assertTrue(corrected)
            after = later().bsc_sequence_recall("Cedar")
            self.assertEqual(len(after["results"]), 2)
            self.assertEqual(
                {row["value"] for row in after["results"]}, {"Review backup"}
            )
            self.assertEqual(
                after["ambiguous_positions"],
                [],
                "two reviewed sources agree; do not demand competing-action review",
            )
            self.assertFalse(after["complete_sequence"])
            self.assertFalse(after["exhaustive"])
            for index, row in enumerate(after["results"]):
                self.assertEqual(row["citation"]["revision_id"], row["id"])
                self.assertIn(row["citation"]["fact_id"], ids)
                later()._request(
                    "forget",
                    {"id": row["id"], "request_id": "forget-step-" + str(index)},
                )
            empty = later().bsc_sequence_recall("Cedar")
            self.assertEqual(empty["results"], [])
            self.assertEqual(empty["ambiguous_positions"], [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def agreeing_sources(self):
        first = remember_verified(
            self.store, "Cedar | step:1 | Review backup", "fixture"
        )
        second = remember_verified(
            self.store, "Cedar | step:1 | Review restore", "fixture"
        )
        self.service.dispatch(
            "correct",
            {
                "id": second["id"],
                "content": "Cedar | step:1 | Review backup",
                "source": "explicit-step-review",
                "request_id": "align-local",
            },
        )
        return first

    def test_direct_service_count_values_not_rows_without_collapsing_citations(self):
        self.agreeing_sources()
        for result in (
            self.store.bsc_sequence_recall("Cedar"),
            self.service.dispatch("bsc_sequence_recall", {"episode": "Cedar"}),
        ):
            self.assertEqual(len(result["results"]), 2)
            self.assertEqual(result["ambiguous_positions"], [])
            self.assertEqual(len({row["id"] for row in result["results"]}), 2)
        # Case is literal evidence, not an equivalence normalization.
        remember_verified(self.store, "Cedar | step:1 | Review Backup", "fixture")
        remember_verified(self.store, "Cedar | step:2 | Inspect evidence", "fixture")
        for result in (
            self.store.bsc_sequence_recall("Cedar", limit=1),
            self.service.dispatch(
                "bsc_sequence_recall", {"episode": "Cedar", "limit": 1}
            ),
        ):
            self.assertEqual(result["ambiguous_positions"], [1])
            self.assertEqual(len(result["results"]), 1)
            self.assertFalse(result["exhaustive"])
            self.assertFalse(result["complete_sequence"])
            self.assertEqual(result["candidate_limit"], 64)

    def test_excluded_and_wrong_episode_sources_cannot_create_ambiguity(self):
        from palimpsest.identity import Identity

        self.agreeing_sources()
        remember_verified(
            self.store,
            "Cedar | step:1 | Private alternative",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        remember_verified(
            self.store,
            "Cedar | step:1 | Operational alternative",
            "fixture",
            category="operational",
        )
        remember_verified(self.store, "cedar | step:1 | Wrong case", "fixture")
        for category in ("general", "secret", "do_not_remember", "query_negative"):
            self.store.remember(
                "Cedar | step:1 | Excluded " + category, "fixture", category=category
            )
        result = self.store.bsc_sequence_recall(
            "Cedar", prefetch=True, principal=Identity("reader", "fixture", "global")
        )
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(result["ambiguous_positions"], [])
        self.assertEqual({row["value"] for row in result["results"]}, {"Review backup"})
        foreign = Store(self.path, namespace="foreign", initialize=False)
        self.assertEqual(
            foreign.bsc_sequence_recall("Cedar")["ambiguous_positions"], []
        )
        self.assertEqual(foreign.bsc_sequence_recall("Cedar")["results"], [])

    def test_cached_restart_and_late_forget_recheck_before_value_classification(self):
        from unittest.mock import patch

        from palimpsest import holographic

        self.agreeing_sources()
        alternative = remember_verified(
            self.store, "Cedar | step:1 | Review restore", "fixture"
        )
        ids = [row["id"] for row in self.store.bsc_sequence_recall("Cedar")["results"]]
        self.service.dispatch("bsc_rebuild", {"fact_ids": ids})
        fresh = Store(self.path, read_only=True, initialize=False)
        before = self.path.read_bytes()
        self.assertEqual(
            fresh.bsc_sequence_recall("Cedar", limit=1)["ambiguous_positions"], [1]
        )
        self.assertEqual(self.path.read_bytes(), before)
        original = holographic.unpermute
        fired = False

        def forget_once(*args):
            nonlocal fired
            if not fired:
                fired = True
                self.store.forget(alternative["id"])
            return original(*args)

        with patch.object(holographic, "unpermute", side_effect=forget_once):
            result = self.store.bsc_sequence_recall("Cedar")
        self.assertTrue(fired)
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(result["ambiguous_positions"], [])
        self.assertEqual({row["value"] for row in result["results"]}, {"Review backup"})

    def test_real_stdio_mcp_preserves_agreeing_evidence_and_non_exhaustiveness(self):
        import asyncio
        import json
        import os
        import sys

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.agreeing_sources()

        async def exercise():
            parameters = StdioServerParameters(
                command=sys.executable,
                args=[
                    str(Path(__file__).parents[1] / "adapters/palimpsest_mcp.py"),
                    "--db",
                    str(self.path),
                ],
                env={k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ},
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tool = next(
                        t
                        for t in (await session.list_tools()).tools
                        if t.name == "memory_bsc_sequence_recall"
                    )
                    self.assertTrue(tool.annotations.readOnlyHint)
                    response = await session.call_tool(tool.name, {"episode": "Cedar"})
                    self.assertFalse(response.isError)
                    result = json.loads(response.content[0].text)
                    self.assertEqual(len(result["results"]), 2)
                    self.assertEqual(result["ambiguous_positions"], [])
                    self.assertFalse(result["complete_sequence"])
                    self.assertFalse(result["exhaustive"])
                    for row in result["results"]:
                        self.assertEqual(row["citation"]["revision_id"], row["id"])

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))
