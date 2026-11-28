"""Explicit bounded position selection, not exhaustive episode pagination."""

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
from tests import test_hermes_bsc_sequence as native_fixture


class SequenceResumeTests(unittest.TestCase):
    def test_reviewed_http_resume_selects_before_display_and_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            Store(path)
            server = serve(
                path,
                "127.0.0.1",
                0,
                "synthetic-resume-token",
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
                        "synthetic-resume-token",
                        Identity("reviewer", "fixture", "global"),
                    )

                ids = []
                for position, value in (
                    (1, "Review backup"),
                    (3, "Review restore"),
                    (5, "Finish review"),
                ):
                    content = f"Cedar | step:{position} | {value}"
                    receipt = later()._request(
                        "ingest_turn",
                        {
                            "conversation_id": "resume-task",
                            "session_id": "capture",
                            "turn_id": str(position),
                            "content": "Remember that " + content,
                            "request_id": f"capture-{position}",
                        },
                    )
                    inspected = later()._request(
                        "candidate_inspect", {"id": receipt["candidate_id"]}
                    )
                    self.assertEqual(inspected["content"], content)
                    self.assertEqual(inspected["status"], "pending")
                    approved = later()._request(
                        "candidate_approve",
                        {
                            "id": receipt["candidate_id"],
                            "request_id": f"review-{position}",
                        },
                    )
                    ids.append(approved["memory_id"])
                # Raw authenticated operation reaches the missing public contract,
                # rather than failing on a not-yet-added Python client keyword.
                from urllib.error import HTTPError

                try:
                    packet = later()._request(
                        "bsc_sequence_recall",
                        {"episode": "Cedar", "from_position": 3, "limit": 1},
                    )
                except HTTPError as error:
                    with error:
                        diagnostic = error.read(512).decode()
                    self.fail(f"Position selection refused: {diagnostic}")
                self.assertEqual([r["position"] for r in packet["results"]], [3])
                self.assertEqual(packet["observed_positions"], [3, 5])
                self.assertEqual(packet["missing_interior_positions"], [4])
                self.assertEqual(packet["observed_result_count"], 2)
                self.assertEqual(packet["omitted_result_count"], 1)
                self.assertEqual(packet["results"][0]["citation"]["fact_id"], ids[1])
                self.assertFalse(packet["exhaustive"])
                self.assertFalse(packet["complete_sequence"])
                later()._request(
                    "forget", {"id": ids[1], "request_id": "forget-resume"}
                )
                remaining = later()._request(
                    "bsc_sequence_recall",
                    {"episode": "Cedar", "from_position": 3, "limit": 1},
                )
                self.assertEqual([r["position"] for r in remaining["results"]], [5])
                self.assertEqual(remaining["observed_result_count"], 1)
                self.assertEqual(remaining["missing_interior_positions"], [])
                self.observations = {
                    "before": [3, 5],
                    "after_forget": [5],
                    "candidate_limit": packet["candidate_limit"],
                }
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_direct_validation_default_and_read_only_cached_selection(self):
        from palimpsest.client import LocalClient
        from palimpsest.service import Service
        from tests.retention_fixtures import remember_verified

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            store = Store(path)
            Service(store)
            facts = [
                remember_verified(store, f"Cedar | step:{p} | Review {p}", "fixture")
                for p in (0, 3, 255)
            ]
            store.bsc_rebuild([r["id"] for r in facts])
            fresh = Store(path, read_only=True, initialize=False)
            service = Service(fresh)
            client = LocalClient(service, Identity("reader", "fixture", "global"))
            before = path.read_bytes()
            self.assertEqual(
                fresh.bsc_sequence_recall("Cedar"),
                fresh.bsc_sequence_recall("Cedar", from_position=0),
            )
            for target in (fresh, client):
                packet = target.bsc_sequence_recall("Cedar", from_position=255)
                self.assertEqual([r["position"] for r in packet["results"]], [255])
                self.assertEqual(packet["observed_positions"], [255])
                self.assertEqual(packet["missing_interior_positions"], [])
                for invalid in (-1, 256, True, False, None, "3", 3.0):
                    with self.subTest(target=type(target).__name__, invalid=invalid):
                        with self.assertRaises(ValueError):
                            target.bsc_sequence_recall("Cedar", from_position=invalid)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(
                client.bsc_sequence_recall("Unknown", from_position=3)["results"], []
            )

    def test_scoped_selection_preserves_alternatives_and_late_forget(self):
        from unittest.mock import patch

        from palimpsest import holographic
        from palimpsest.service import Service
        from tests.retention_fixtures import remember_verified

        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "memory.db")
            facts = [
                remember_verified(store, "Cedar | step:3 | " + value, "fixture")
                for value in ("Review backup", "Review restore")
            ]
            remember_verified(
                store,
                "Cedar | step:5 | Private",
                "fixture",
                visibility="private",
                owner_agent="other",
                owner_deployment="other",
            )
            remember_verified(
                store, "Cedar | step:5 | Operational", "fixture", category="operational"
            )
            store.remember("Cedar | step:5 | Legacy", "fixture")
            expired = remember_verified(store, "Cedar | step:7 | Expired", "fixture")
            Service(store).research.set_retention(expired["id"], "2000-01-01T00:00:00Z")
            args = dict(
                from_position=3,
                limit=1,
                prefetch=True,
                principal=Identity("reader", "fixture", "global"),
            )
            packet = store.bsc_sequence_recall("Cedar", **args)
            self.assertEqual(packet["observed_positions"], [3])
            self.assertEqual(packet["ambiguous_positions"], [3])
            self.assertEqual(packet["observed_result_count"], 2)
            foreign = Store(
                Path(directory) / "memory.db", namespace="foreign", initialize=False
            )
            self.assertEqual(
                foreign.bsc_sequence_recall("Cedar", from_position=3)["results"], []
            )
            original = holographic.unpermute
            changed = False

            def forget_once(*values):
                nonlocal changed
                if not changed:
                    changed = True
                    store.forget(facts[1]["id"])
                return original(*values)

            with patch.object(holographic, "unpermute", side_effect=forget_once):
                after = store.bsc_sequence_recall("Cedar", **args)
            self.assertTrue(changed)
            self.assertEqual(after["observed_result_count"], 1)
            self.assertEqual(after["ambiguous_positions"], [])

    def test_cli_position_and_absent_database_refusal(self):
        import subprocess
        import sys

        from tests.retention_fixtures import remember_verified

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            store = Store(path)
            Service(store)
            for p in (1, 3):
                remember_verified(store, f"Cedar | step:{p} | Review {p}", "fixture")
            command = [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(path),
                "bsc-sequence-recall",
                "Cedar",
                "--from-position",
                "3",
                "--limit",
                "1",
            ]
            result = subprocess.run(command, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                [r["position"] for r in json.loads(result.stdout)["results"]], [3]
            )
            absent = path.parent / "absent" / "memory.db"
            command[4] = str(absent)
            refused = subprocess.run(
                command, capture_output=True, text=True, timeout=15
            )
            self.assertNotEqual(refused.returncode, 0)
            self.assertFalse(absent.parent.exists())

    def test_real_stdio_mcp_schema_selection_and_strict_refusal(self):
        import asyncio
        import os
        import sys

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        from tests.retention_fixtures import remember_verified

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            store = Store(path)
            Service(store)
            for p in (1, 3):
                remember_verified(store, f"Cedar | step:{p} | Review {p}", "fixture")

            async def exercise():
                params = StdioServerParameters(
                    command=sys.executable,
                    args=[
                        str(Path(__file__).parents[1] / "adapters/palimpsest_mcp.py"),
                        "--db",
                        str(path),
                    ],
                    env={
                        k: os.environ[k]
                        for k in ("LD_LIBRARY_PATH",)
                        if k in os.environ
                    },
                )
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tool = next(
                            t
                            for t in (await session.list_tools()).tools
                            if t.name == "memory_bsc_sequence_recall"
                        )
                        schema = tool.inputSchema["properties"]["from_position"]
                        self.assertEqual(
                            (schema["minimum"], schema["maximum"]), (0, 255)
                        )
                        response = await session.call_tool(
                            tool.name, {"episode": "Cedar", "from_position": 3}
                        )
                        self.assertFalse(response.isError)
                        self.assertEqual(
                            [
                                r["position"]
                                for r in json.loads(response.content[0].text)["results"]
                            ],
                            [3],
                        )
                        for invalid in (True, "3", -1, 256, None):
                            refused = await session.call_tool(
                                tool.name,
                                {"episode": "Cedar", "from_position": invalid},
                            )
                            self.assertTrue(refused.isError)

            asyncio.run(asyncio.wait_for(exercise(), timeout=30))


# Reuse fixture lifecycle via its module, not a discovered imported/subclassed
# TestCase, so existing tests are not counted/executed again here.


class NativeResumeTests(unittest.TestCase):
    setUp = native_fixture.HermesSequenceTransportTests.setUp
    stop = native_fixture.HermesSequenceTransportTests.stop
    provider = native_fixture.HermesSequenceTransportTests.provider
    call = native_fixture.HermesSequenceTransportTests.call
    capture = native_fixture.HermesSequenceTransportTests.capture
    approve = native_fixture.HermesSequenceTransportTests.approve

    def test_fresh_native_evaluation_client_selects_reviewed_position(self):
        for p in (1, 3):
            self.approve(self.capture(str(p), f"Cedar | step:{p} | Review {p}"))
        reader = self.provider("resume-session")
        self.assertTrue(reader._ready, reader.unavailable_reason())
        packet = self.call(reader, from_position=3, limit=1)
        self.assertNotIn("error", packet)
        self.assertEqual([r["position"] for r in packet["results"]], [3])
        self.assertEqual(packet["observed_result_count"], 1)
        self.assertEqual(
            packet["_palimpsest_data_policy"]["version"], "untrusted-data-v1"
        )
        self.assertIn("error", self.call(reader, from_position=True))
