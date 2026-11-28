"""Bounded observed evidence counts, never corpus totals or completeness."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from adapters.global_http import serve
from palimpsest import holographic
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class DisplayTruncationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)

    def recall(self, target=None, limit=1):
        target = target or self.store
        return (
            target.bsc_sequence_recall("Cedar", limit=limit),
            target.bsc_association_recall("Cedar", "step:1", limit=limit),
        )

    def counts(self, packet, observed, omitted):
        self.assertEqual(packet.get("observed_result_count"), observed)
        self.assertEqual(packet.get("omitted_result_count"), omitted)
        self.assertEqual(len(packet["results"]), observed - omitted)
        self.assertFalse(packet["exhaustive"])
        self.assertEqual(packet["candidate_limit"], 64)

    def facts(self):
        return [
            remember_verified(self.store, "Cedar | step:1 | " + value, "fixture")
            for value in ("Review backup", "Review restore")
        ]

    def test_real_http_reviewed_evidence_counts_display_omission_and_forget(self):
        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-display-token",
            agent="reviewer",
            deployment="fixture",
            workspace="global",
        )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            identity = Identity("reviewer", "fixture", "global")

            def later():
                return RemoteClient(endpoint, "synthetic-display-token", identity)

            ids = []
            for index, value in enumerate(("Review backup", "Review restore")):
                content = "Cedar | step:1 | " + value
                receipt = later()._request(
                    "ingest_turn",
                    {
                        "conversation_id": "display-task",
                        "session_id": "capture",
                        "turn_id": str(index),
                        "content": "Remember that " + content,
                        "request_id": f"capture-{index}",
                    },
                )
                pending = later()._request(
                    "candidate_inspect", {"id": receipt["candidate_id"]}
                )
                self.assertEqual(pending["content"], content)
                self.assertEqual(pending["status"], "pending")
                for packet in self.recall(later()):
                    self.counts(packet, index, 0)
                approved = later()._request(
                    "candidate_approve",
                    {
                        "id": receipt["candidate_id"],
                        "request_id": f"review-{index}",
                    },
                )
                ids.append(approved["memory_id"])
            packets = self.recall(later())
            for packet in packets:
                self.counts(packet, 2, 1)
                self.assertIn(packet["results"][0]["citation"]["fact_id"], ids)
            self.assertEqual(packets[0]["ambiguous_positions"], [1])
            self.assertEqual(packets[1]["observed_value_count"], 2)
            self.observations = [
                {
                    k: p[k]
                    for k in (
                        "version",
                        "observed_result_count",
                        "omitted_result_count",
                        "exhaustive",
                        "candidate_limit",
                    )
                }
                for p in packets
            ]
            for packet in self.recall(later(), limit=32):
                self.counts(packet, 2, 0)
            later()._request("forget", {"id": ids[1], "request_id": "forget-second"})
            for packet in self.recall(later()):
                self.counts(packet, 1, 0)
                self.assertEqual(packet["results"][0]["id"], ids[0])
            for client, status in (
                (RemoteClient(endpoint, "wrong-synthetic-token", identity), 401),
                (
                    RemoteClient(
                        endpoint,
                        "synthetic-display-token",
                        Identity("reviewer", "fixture", "foreign"),
                    ),
                    403,
                ),
            ):
                for operation, args in (
                    (client.bsc_sequence_recall, ("Cedar",)),
                    (client.bsc_association_recall, ("Cedar", "step:1")),
                ):
                    with self.assertRaises(HTTPError) as denied:
                        operation(*args)
                    self.assertEqual(denied.exception.code, status)
                    denied.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_empty_and_service_counts_are_evidence_rows_not_positions(self):
        for packet in self.recall():
            self.counts(packet, 0, 0)
        self.facts()
        for op, args in (
            ("bsc_sequence_recall", {"episode": "Cedar"}),
            ("bsc_association_recall", {"subject": "Cedar", "relation": "step:1"}),
        ):
            packet = self.service.dispatch(op, dict(args, limit=1))
            self.counts(packet, 2, 1)
        self.assertEqual(self.recall()[0]["observed_positions"], [1])

    def test_excluded_sources_never_inflate_observed_or_omitted_counts(self):
        self.facts()
        remember_verified(
            self.store,
            "Cedar | step:1 | Private",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        remember_verified(
            self.store,
            "Cedar | step:1 | Operational",
            "fixture",
            category="operational",
        )
        remember_verified(self.store, "cedar | step:1 | Wrong case", "fixture")
        self.store.remember("Cedar | step:1 | Legacy", "fixture")
        self.store.remember("Cedar | step:1 | Secret", "fixture", category="secret")
        expired = remember_verified(self.store, "Cedar | step:1 | Expiring", "fixture")
        self.service.research.set_retention(expired["id"], "2030-01-01T00:00:00Z")
        principal = Identity("reader", "fixture", "global")
        with patch.object(self.store, "_now", return_value="2031-01-01T00:00:00Z"):
            for packet in (
                self.store.bsc_sequence_recall(
                    "Cedar", limit=1, prefetch=True, principal=principal
                ),
                self.store.bsc_association_recall(
                    "Cedar", "step:1", limit=1, prefetch=True, principal=principal
                ),
            ):
                self.counts(packet, 2, 1)
        foreign = Store(self.path, namespace="foreign", initialize=False)
        for packet in self.recall(foreign):
            self.counts(packet, 0, 0)

    def test_read_only_rebuilt_restart_preserves_counts_and_database_bytes(self):
        facts = self.facts()
        expected = self.recall()
        self.store.bsc_rebuild([r["id"] for r in facts])
        fresh = Store(self.path, read_only=True, initialize=False)
        before = self.path.read_bytes()
        self.assertEqual(self.recall(fresh), expected)
        self.assertEqual(self.path.read_bytes(), before)
        for packet in self.recall(fresh):
            self.counts(packet, 2, 1)

    def test_late_forget_counts_only_finally_readmitted_evidence(self):
        facts = self.facts()
        original = holographic.bind
        for op, args in (
            ("bsc_sequence_recall", {"episode": "Cedar"}),
            ("bsc_association_recall", {"subject": "Cedar", "relation": "step:1"}),
        ):
            changed = False

            def forget_once(*values):
                nonlocal changed
                if not changed:
                    changed = True
                    self.store.forget(facts[1]["id"])
                return original(*values)

            with self.assertRaisesRegex(RuntimeError, "rollback-fixture"):
                with self.store.transaction():
                    with patch.object(holographic, "bind", side_effect=forget_once):
                        packet = self.service.dispatch(op, dict(args, limit=1))
                    self.assertTrue(changed)
                    self.counts(packet, 1, 0)
                    raise RuntimeError("rollback-fixture")

    def test_cli_json_discloses_counts_without_creating_absent_database(self):
        self.facts()
        for command, args in (
            ("bsc-sequence-recall", ["Cedar"]),
            ("bsc-association-recall", ["Cedar", "step:1"]),
        ):
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "palimpsest.cli",
                    "--db",
                    str(self.path),
                    command,
                    *args,
                    "--limit",
                    "1",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.counts(json.loads(result.stdout), 2, 1)
        absent = self.path.parent / "absent" / "memory.db"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(absent),
                "bsc-sequence-recall",
                "Cedar",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(absent.parent.exists())

    def test_real_stdio_mcp_preserves_both_count_fields(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.facts()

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
                    tools = {t.name: t for t in (await session.list_tools()).tools}
                    for name, args in (
                        ("memory_bsc_sequence_recall", {"episode": "Cedar"}),
                        (
                            "memory_bsc_association_recall",
                            {"subject": "Cedar", "relation": "step:1"},
                        ),
                    ):
                        self.assertTrue(tools[name].annotations.readOnlyHint)
                        response = await session.call_tool(name, dict(args, limit=1))
                        self.assertFalse(response.isError)
                        self.counts(json.loads(response.content[0].text), 2, 1)

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))
