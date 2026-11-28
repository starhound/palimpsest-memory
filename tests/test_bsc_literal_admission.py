"""Literal-role function words are data, not a natural-language query."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class LiteralAssociationAdmissionTests(unittest.TestCase):
    def test_function_word_roles_recall_exact_reviewed_source(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "memory.db")
            fact = remember_verified(store, "A | is | Review backup", "fixture")
            remember_verified(store, "is | A | Wrong reversed role", "fixture")
            remember_verified(store, "A | was | Wrong predicate", "fixture")
            remember_verified(store, "a | is | Wrong literal case", "fixture")
            service = Service(store)
            for result in (
                store.bsc_association_recall("A", "is"),
                service.dispatch(
                    "bsc_association_recall", {"subject": "A", "relation": "is"}
                ),
            ):
                self.assertEqual([r["id"] for r in result["results"]], [fact["id"]])
                row = result["results"][0]
                self.assertEqual(row["value"], "Review backup")
                self.assertEqual(row["citation"]["fact_id"], fact["id"])
                self.assertFalse(result["exhaustive"])
            self.assertEqual(store.search("A is"), [])
            self.assertEqual(
                service.dispatch("search_hybrid", {"query": "A is"})["results"], []
            )

    def fixture(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        return Store(self.path)

    def test_fallback_keeps_scope_privacy_prefetch_and_provenance_admission(self):
        from palimpsest.identity import Identity

        store = self.fixture()
        fact = remember_verified(store, "A | is | Review backup", "fixture")
        for value, options in (
            (
                "Private",
                dict(
                    visibility="private", owner_agent="other", owner_deployment="other"
                ),
            ),
            ("Operational", dict(category="operational")),
            ("Secret", dict(category="secret")),
            ("Negative", dict(category="query_negative")),
        ):
            if options.get("category") in {"secret", "query_negative"}:
                store.remember("A | is | " + value, "fixture", **options)
            else:
                remember_verified(store, "A | is | " + value, "fixture", **options)
        store.remember("A | is | Legacy", "fixture")
        principal = Identity("reader", "fixture", "global")
        result = store.bsc_association_recall(
            "A", "is", prefetch=True, principal=principal
        )
        self.assertEqual([r["id"] for r in result["results"]], [fact["id"]])
        self.assertEqual(
            result["results"][0]["query_support_version"], "bsc-literal-support-v1"
        )
        foreign = Store(self.path, namespace="foreign", initialize=False)
        self.assertEqual(foreign.bsc_association_recall("A", "is")["results"], [])
        service = Service(store)
        with self.assertRaises(ValueError):
            service.dispatch("search_hybrid", {"query": "A is", "_literal_query": True})
        with self.assertRaisesRegex(ValueError, "function-word-only"):
            store._search("Cedar owner", _literal_query=True)

    def test_projection_restart_expiry_and_forget_keep_current_authority(self):
        from unittest.mock import patch

        store = self.fixture()
        fact = remember_verified(store, "A | is | Review backup", "fixture")
        service = Service(store)
        service.research.set_retention(fact["id"], "2030-01-01T00:00:00Z")
        service.dispatch("bsc_rebuild", {"fact_ids": [fact["id"]]})
        fresh = Store(self.path, read_only=True, initialize=False)
        before = self.path.read_bytes()
        self.assertEqual(
            fresh.bsc_association_recall("A", "is")["results"][0]["id"], fact["id"]
        )
        self.assertEqual(self.path.read_bytes(), before)
        with patch.object(fresh, "_now", return_value="2031-01-01T00:00:00Z"):
            self.assertEqual(fresh.bsc_association_recall("A", "is")["results"], [])
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with store.transaction():
                store.forget(fact["id"])
                self.assertEqual(store.bsc_association_recall("A", "is")["results"], [])
                raise RuntimeError("rollback")
        self.assertEqual(
            store.bsc_association_recall("A", "is")["results"][0]["id"], fact["id"]
        )
        store.forget(fact["id"])
        self.assertEqual(fresh.bsc_association_recall("A", "is")["results"], [])

    def test_late_lifecycle_change_suppresses_literal_fallback_source(self):
        from unittest.mock import patch

        from palimpsest import holographic

        store = self.fixture()
        fact = remember_verified(store, "A | is | Review backup", "fixture")
        self.assertTrue(store.bsc_association_recall("A", "is")["results"])
        original = holographic.bind
        changed = False

        def forget_once(*args):
            nonlocal changed
            if not changed:
                changed = True
                store.forget(fact["id"])
            return original(*args)

        with patch.object(holographic, "bind", side_effect=forget_once):
            result = Service(store).dispatch(
                "bsc_association_recall", {"subject": "A", "relation": "is"}
            )
        self.assertTrue(changed)
        self.assertEqual(result["results"], [])

    def test_reviewed_capture_later_http_task_correction_and_forget(self):
        import json
        import os
        import subprocess
        import sys
        import threading
        from urllib.error import HTTPError

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity

        self.fixture()

        def cli(*args):
            result = subprocess.run(
                [sys.executable, "-m", "palimpsest.cli", "--db", str(self.path), *args],
                capture_output=True,
                text=True,
                timeout=15,
                env=dict(os.environ, PYTHONPATH="."),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        source = "A | is | Review backup"
        receipt = cli(
            "ingest-turn",
            "conversation",
            "session-A",
            "turn-1",
            "Remember that " + source,
            "--request-id",
            "capture-1",
        )
        pending = cli("candidate-inspect", receipt["candidate_id"])
        self.assertEqual(pending["content"], source)
        self.assertEqual(pending["status"], "pending")
        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-literal-token",
            agent="writer",
            deployment="fixture",
            workspace="global",
        )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            identity = Identity("reader", "fixture", "global")
            credential = server.RequestHandlerClass.security.provision(
                "reader", "fixture", "global", "agent"
            )

            def later():
                return RemoteClient(endpoint, credential["token"], identity)

            self.assertEqual(later().bsc_association_recall("A", "is")["results"], [])
            reviewed = cli(
                "candidate-approve", receipt["candidate_id"], "--request-id", "review-1"
            )
            fact_id = reviewed["memory_id"]
            result = later().bsc_association_recall("A", "is")
            self.assertEqual([r["id"] for r in result["results"]], [fact_id])
            self.assertEqual(result["results"][0]["value"], "Review backup")
            self.assertEqual(result["results"][0]["citation"]["fact_id"], fact_id)
            cli(
                "correct",
                fact_id,
                "A | is | Review restore",
                "--source",
                "explicit-local-review",
                "--request-id",
                "correction-1",
            )
            current = later().bsc_association_recall("A", "is")["results"]
            self.assertEqual([r["value"] for r in current], ["Review restore"])
            self.assertNotEqual(current[0]["id"], fact_id)
            cli("forget", current[0]["id"], "--request-id", "forget-1")
            self.assertEqual(later().bsc_association_recall("A", "is")["results"], [])
            for reader, expected in (
                (RemoteClient(endpoint, "wrong-synthetic", identity), 401),
                (
                    RemoteClient(
                        endpoint,
                        credential["token"],
                        Identity("reader", "fixture", "foreign"),
                    ),
                    403,
                ),
            ):
                with self.assertRaises(HTTPError) as denied:
                    reader.bsc_association_recall("A", "is")
                self.assertEqual(denied.exception.code, expected)
                denied.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def test_real_stdio_discovery_and_literal_tool_call(self):
        import asyncio
        import json
        import os
        import sys

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        store = self.fixture()
        fact = remember_verified(store, "A | is | Review backup", "fixture")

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
                    result = await session.call_tool(
                        tool.name, {"subject": "A", "relation": "is"}
                    )
                    self.assertFalse(result.isError)
                    self.assertEqual(
                        [
                            r["id"]
                            for r in json.loads(result.content[0].text)["results"]
                        ],
                        [fact["id"]],
                    )

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))

    def test_fallback_keeps_support_and_conflict_refusals(self):
        store = self.fixture()
        fact = remember_verified(store, "The Who | is | Ready", "fixture")
        self.assertEqual(
            store.bsc_association_recall("The Who", "is")["results"][0]["id"],
            fact["id"],
        )
        for column, value in (
            ("support_score", 0.1),
            ("conflict_status", "unresolved"),
        ):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with store.transaction() as db:
                    db.execute(
                        f"UPDATE memories SET {column}=? WHERE id=?",
                        (value, fact["id"]),
                    )
                    self.assertEqual(
                        store.bsc_association_recall("The Who", "is")["results"], []
                    )
                    raise RuntimeError("rollback")
        self.assertEqual(
            store.bsc_association_recall("The Who", "is")["results"][0]["id"],
            fact["id"],
        )
