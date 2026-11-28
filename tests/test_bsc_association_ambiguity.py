"""A truncated literal lookup must not masquerade as a unique task decision."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class AssociationAmbiguityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)

    def test_limit_one_reports_competing_eligible_values_before_truncation(self):
        for value in ("Review backup", "Review restore"):
            remember_verified(self.store, "Cedar | next action | " + value, "fixture")
        for result in (
            self.store.bsc_association_recall("Cedar", "next action", limit=1),
            self.service.dispatch(
                "bsc_association_recall",
                {"subject": "Cedar", "relation": "next action", "limit": 1},
            ),
        ):
            self.assertEqual(len(result["results"]), 1)
            self.assertEqual(result.get("value_ambiguity"), "observed_multiple")
            self.assertEqual(result["observed_value_count"], 2)
            self.assertFalse(result["exhaustive"])
            self.assertEqual(result["candidate_limit"], 64)
            self.assertEqual(
                result["results"][0]["citation"]["fact_id"], result["results"][0]["id"]
            )

    def test_excluded_and_wrong_literal_values_do_not_create_ambiguity(self):
        from palimpsest.identity import Identity

        fact = remember_verified(self.store, "A | is | Review backup", "fixture")
        remember_verified(
            self.store,
            "A | is | Hidden alternative",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        remember_verified(self.store, "a | is | Wrong case", "fixture")
        remember_verified(self.store, "A | was | Wrong relation", "fixture")
        remember_verified(
            self.store,
            "A | is | Operational alternative",
            "fixture",
            category="operational",
        )
        self.store.remember("A | is | Legacy alternative", "fixture")
        for category in ("secret", "query_negative", "do_not_remember"):
            self.store.remember(
                "A | is | Excluded " + category, "fixture", category=category
            )
        result = self.store.bsc_association_recall(
            "A",
            "is",
            limit=1,
            prefetch=True,
            principal=Identity("reader", "fixture", "global"),
        )
        self.assertEqual([r["id"] for r in result["results"]], [fact["id"]])
        self.assertEqual(result["observed_value_count"], 1)
        self.assertEqual(result["value_ambiguity"], "not_observed")
        foreign = Store(self.path, namespace="foreign", initialize=False)
        result = foreign.bsc_association_recall("A", "is")
        self.assertEqual(result["observed_value_count"], 0)
        self.assertEqual(result["value_ambiguity"], "not_observed")
        self.assertEqual(result["retrieval_status"], "insufficient_evidence")

    def test_late_forget_is_removed_before_count_and_read_only_restart(self):
        from unittest.mock import patch

        from palimpsest import holographic

        first = remember_verified(
            self.store, "Cedar | next action | Review backup", "fixture"
        )
        second = remember_verified(
            self.store, "Cedar | next action | Review restore", "fixture"
        )
        self.service.dispatch("bsc_rebuild", {"fact_ids": [first["id"], second["id"]]})
        fresh = Store(self.path, read_only=True, initialize=False)
        before = self.path.read_bytes()
        self.assertEqual(
            fresh.bsc_association_recall("Cedar", "next action", limit=1)[
                "observed_value_count"
            ],
            2,
        )
        self.assertEqual(self.path.read_bytes(), before)
        original = holographic.bind
        changed = False

        def forget_once(*args):
            nonlocal changed
            if not changed:
                changed = True
                self.store.forget(second["id"])
            return original(*args)

        with patch.object(holographic, "bind", side_effect=forget_once):
            result = self.store.bsc_association_recall("Cedar", "next action", limit=1)
        self.assertTrue(changed)
        self.assertEqual(result["observed_value_count"], 1)
        self.assertEqual(result["value_ambiguity"], "not_observed")
        self.assertEqual(result["results"][0]["id"], first["id"])

    def test_reviewed_http_later_task_requires_review_then_correction_and_forget(self):
        import threading

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity

        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-ambiguity-token",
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
                    "synthetic-ambiguity-token",
                    Identity("reviewer", "fixture", "global"),
                )

            ids = []
            for index, value in enumerate(("Review backup", "Review restore")):
                receipt = later()._request(
                    "ingest_turn",
                    {
                        "conversation_id": "task",
                        "session_id": "A",
                        "turn_id": str(index),
                        "content": "Remember that Cedar | next action | " + value,
                        "request_id": "capture-" + str(index),
                    },
                )
                pending = later()._request(
                    "candidate_inspect", {"id": receipt["candidate_id"]}
                )
                self.assertEqual(pending["content"], "Cedar | next action | " + value)
                self.assertEqual(pending["status"], "pending")
                approved = later()._request(
                    "candidate_approve",
                    {
                        "id": receipt["candidate_id"],
                        "request_id": "review-" + str(index),
                    },
                )
                ids.append(approved["memory_id"])
            result = later().bsc_association_recall("Cedar", "next action", limit=1)
            self.assertEqual(len(result["results"]), 1)
            self.assertEqual(result["observed_value_count"], 2)
            self.assertEqual(result["value_ambiguity"], "observed_multiple")
            # A deterministic consumer refuses a single-action decision despite
            # the one-row display. This is a contract check, not model gain.
            decision = (
                "review competing evidence"
                if result["value_ambiguity"] == "observed_multiple"
                else "inspect displayed evidence"
            )
            self.assertEqual(decision, "review competing evidence")
            corrected = later()._request(
                "correct",
                {
                    "id": ids[1],
                    "content": "Cedar | next action | Review backup",
                    "source": "explicit-task-review",
                    "request_id": "correct-1",
                },
            )
            result = later().bsc_association_recall("Cedar", "next action")
            self.assertEqual(len(result["results"]), 2)
            self.assertEqual(result["observed_value_count"], 1)
            self.assertEqual(result["value_ambiguity"], "not_observed")
            self.assertEqual({r["value"] for r in result["results"]}, {"Review backup"})
            for index, row in enumerate(result["results"]):
                self.assertEqual(row["citation"]["revision_id"], row["id"])
                self.assertIn(row["citation"]["fact_id"], ids)
                later()._request(
                    "forget", {"id": row["id"], "request_id": "forget-" + str(index)}
                )
            self.assertTrue(corrected)
            self.assertEqual(
                later().bsc_association_recall("Cedar", "next action")[
                    "observed_value_count"
                ],
                0,
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_real_stdio_mcp_keeps_bounded_ambiguity_metadata(self):
        import asyncio
        import json
        import os
        import sys

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        for value in ("Review backup", "Review restore"):
            remember_verified(self.store, "Cedar | next action | " + value, "fixture")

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
                        if t.name == "memory_bsc_association_recall"
                    )
                    self.assertTrue(tool.annotations.readOnlyHint)
                    response = await session.call_tool(
                        tool.name,
                        {"subject": "Cedar", "relation": "next action", "limit": 1},
                    )
                    self.assertFalse(response.isError)
                    result = json.loads(response.content[0].text)
                    self.assertEqual(len(result["results"]), 1)
                    self.assertEqual(result["observed_value_count"], 2)
                    self.assertEqual(result["value_ambiguity"], "observed_multiple")

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))
