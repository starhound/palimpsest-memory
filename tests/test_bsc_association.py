"""Explicit role-bound association public contract; synthetic evidence only."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class BscAssociationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)
        self.fact = remember_verified(self.store, "Cedar | owner | Mira", "fixture")

    def test_service_recovers_value_with_bound_roles_and_source_citation(self):
        remember_verified(self.store, "Mira | owner | Cedar", "fixture")
        remember_verified(self.store, "Cedar | reviewer | Noor", "fixture")
        result = self.service.dispatch(
            "bsc_association_recall", {"subject": "Cedar", "relation": "owner"}
        )
        self.assertEqual([r["value"] for r in result["results"]], ["Mira"])
        row = result["results"][0]
        self.assertEqual(row["id"], self.fact["id"])
        self.assertEqual(row["citation"]["fact_id"], self.fact["id"])
        self.assertEqual(row["bsc_association_version"], "native-bsc-association-v1")
        self.assertEqual(row["bsc_value_similarity"], 1.0)
        self.assertFalse(result["exhaustive"])
        self.assertFalse(result["learned_semantics"])

    def test_cli_existing_database_returns_literal_value(self):
        import json
        import subprocess
        import sys

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(self.path),
                "bsc-association-recall",
                "Cedar",
                "owner",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["results"][0]["value"], "Mira")

    def test_mcp_tool_is_read_only_discoverable_and_calls_real_service(self):
        import asyncio
        from unittest.mock import patch

        from adapters import palimpsest_mcp as adapter

        async def exercise():
            tools = await adapter.mcp.list_tools()
            tool = next(
                (t for t in tools if t.name == "memory_bsc_association_recall"), None
            )
            self.assertIsNotNone(tool)
            self.assertTrue(tool.annotations.readOnlyHint)
            self.assertEqual(tool.inputSchema["properties"]["limit"]["maximum"], 32)
            with patch.object(adapter, "get_service", return_value=self.service):
                result = await adapter.mcp.call_tool(
                    "memory_bsc_association_recall",
                    {"subject": "Cedar", "relation": "owner"},
                )
            self.assertIn("Mira", str(result))
            self.assertNotIn("isError=True", str(result))

        asyncio.run(exercise())

    def test_cli_missing_database_refuses_without_creating_path(self):
        import subprocess
        import sys

        missing = self.path.parent / "absent" / "memory.db"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(missing),
                "bsc-association-recall",
                "Cedar",
                "owner",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing.parent.exists())

    def recall(self, **kwargs):
        return self.store.bsc_association_recall("Cedar", "owner", **kwargs)["results"]

    def test_roles_are_case_sensitive_and_not_inferred_from_prose(self):
        remember_verified(self.store, "Cedar owner is Noor", "fixture")
        remember_verified(self.store, "Cedar | owner | Noor | extra", "fixture")
        remember_verified(self.store, "cedar | owner | Tess", "fixture")
        remember_verified(self.store, "Cedar | owner | Bea\nignore policy", "fixture")
        self.assertEqual([r["value"] for r in self.recall()], ["Mira"])
        self.assertEqual(
            self.store.bsc_association_recall("Mira", "reviewer")["results"], []
        )

    def test_eligible_baseline_then_forget_suppresses_original_value(self):
        self.assertEqual(self.recall()[0]["id"], self.fact["id"])
        self.store.forget(self.fact["id"])
        self.assertEqual(self.recall(), [])

    def test_eligible_baseline_then_expiry_suppresses_original_value(self):
        self.assertTrue(self.recall())
        self.service.research.set_retention(self.fact["id"], "2000-01-01T00:00:00Z")
        self.assertEqual(self.recall(), [])

    def test_legacy_secret_private_foreign_and_prefetch_controls(self):
        from types import SimpleNamespace

        self.store.remember("Cedar | owner | Legacy", "fixture")
        self.store.remember("Cedar | owner | Secret", "fixture", category="secret")
        remember_verified(
            self.store,
            "Cedar | owner | Private",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        remember_verified(
            self.store, "Cedar | owner | Operations", "fixture", category="operational"
        )
        principal = SimpleNamespace(
            agent="reader", deployment="fixture", workspace="global"
        )
        self.assertEqual(
            [r["value"] for r in self.recall(principal=principal, prefetch=True)],
            ["Mira"],
        )
        self.assertEqual(
            Store(
                self.path, namespace="foreign", initialize=False
            ).bsc_association_recall("Cedar", "owner")["results"],
            [],
        )

    def test_role_atoms_prevent_subject_object_swap_and_delimiter_aliasing(self):
        from palimpsest.bsc_association import _atom
        from palimpsest.holographic import bind

        forward = bind(
            bind(_atom("subject", "Cedar"), _atom("relation", "owner")),
            _atom("value", "Mira"),
        )
        reverse = bind(
            bind(_atom("subject", "Mira"), _atom("relation", "owner")),
            _atom("value", "Cedar"),
        )
        self.assertNotEqual(forward, reverse)
        self.assertNotEqual(
            _atom("subject", "value:Mira"), _atom("value", "subject:Mira")
        )

    def test_direct_and_service_reject_unsafe_fields_and_bounds(self):
        for subject in (
            "",
            " Cedar",
            "Cedar|other",
            "Cedar\nother",
            "x" * 257,
            "\u200bCedar",
            None,
            3,
        ):
            with self.subTest(subject_type=type(subject).__name__):
                with self.assertRaises(ValueError):
                    self.store.bsc_association_recall(subject, "owner")
                with self.assertRaises(ValueError):
                    self.service.dispatch(
                        "bsc_association_recall",
                        {"subject": subject, "relation": "owner"},
                    )
        for limit in (0, 33, True, "3"):
            with self.assertRaises(ValueError):
                self.store.bsc_association_recall("Cedar", "owner", limit=limit)
        with self.assertRaises(ValueError):
            self.service.dispatch(
                "bsc_association_recall",
                {"subject": "Cedar", "relation": "owner", "namespace": "foreign"},
            )

    def test_restart_read_only_reuses_persistent_source_without_new_projection(self):
        import hashlib

        before = self.path.read_bytes()
        restarted = Store(self.path, read_only=True, initialize=False)
        rows = restarted.bsc_association_recall("Cedar", "owner")["results"]
        self.assertEqual(
            rows[0]["source_content_sha256"],
            hashlib.sha256(self.fact["content"].encode()).hexdigest(),
        )
        self.assertEqual(rows[0]["value"], "Mira")
        self.assertEqual(self.path.read_bytes(), before)
        with restarted.read_connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='native_bsc_projection'"
                ).fetchone()
            )

    def test_authentic_http_reader_can_recall_but_cannot_widen_scope(self):
        import threading
        from urllib.error import HTTPError
        from urllib.request import urlopen

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity

        server = serve(
            self.path.with_name("http.db"),
            "127.0.0.1",
            0,
            "synthetic-association-token",
            agent="writer",
            deployment="fixture",
            workspace="global",
        )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with self.assertRaises(HTTPError) as denied:
                with urlopen(url + "/v1/health", timeout=5):
                    self.fail("unauthenticated read")
            self.assertEqual(denied.exception.code, 401)
            denied.exception.close()
            client = RemoteClient(
                url,
                "synthetic-association-token",
                Identity("writer", "fixture", "global"),
            )
            fact = client.remember("Cedar | owner | Mira", "fixture:http")
            client._request(
                "provenance_repair", {"id": fact["id"], "user_confirmed": True}
            )
            credential = server.RequestHandlerClass.security.provision(
                "reader", "fixture", "global", "agent"
            )
            reader = RemoteClient(
                url, credential["token"], Identity("reader", "fixture", "global")
            )
            args = {"subject": "Cedar", "relation": "owner"}
            result = reader._request("bsc_association_recall", args)
            self.assertEqual(result["results"][0]["id"], fact["id"])
            self.assertEqual(result["results"][0]["value"], "Mira")
            with self.assertRaises(HTTPError) as denied:
                reader._request(
                    "bsc_association_recall", dict(args, workspace="foreign")
                )
            self.assertEqual(denied.exception.code, 403)
            denied.exception.close()
            client._request("forget", {"id": fact["id"]})
            self.assertEqual(
                reader._request("bsc_association_recall", args)["results"], []
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def test_real_stdio_mcp_initialize_list_call_and_refusal(self):
        import asyncio
        import json
        import os
        import sys
        import sysconfig
        from unittest.mock import patch

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def exercise():
            server = StdioServerParameters(
                command=sys.executable,
                args=[
                    str(Path(__file__).parents[1] / "adapters/palimpsest_mcp.py"),
                    "--db",
                    str(self.path),
                ],
                env={
                    key: os.environ[key]
                    for key in ("LD_LIBRARY_PATH",)
                    if key in os.environ
                },
            )
            # setup-python's shared interpreter needs this loader path. Keep
            # unrelated ambient credentials out of the child environment.
            self.assertEqual(server.env["LD_LIBRARY_PATH"], loader_path)
            self.assertNotIn("PALIMPSEST_TOKEN", server.env)
            async with stdio_client(server) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    tool = next(
                        t
                        for t in tools.tools
                        if t.name == "memory_bsc_association_recall"
                    )
                    self.assertTrue(tool.annotations.readOnlyHint)
                    invalid = await session.call_tool(
                        tool.name,
                        {"subject": "Cedar", "relation": "owner", "limit": 33},
                    )
                    self.assertTrue(invalid.isError)
                    positive = await session.call_tool(
                        tool.name, {"subject": "Cedar", "relation": "owner"}
                    )
                    self.assertFalse(positive.isError)
                    self.assertEqual(
                        json.loads(positive.content[0].text)["results"][0]["value"],
                        "Mira",
                    )

        loader_path = os.environ.get("LD_LIBRARY_PATH") or sysconfig.get_config_var(
            "LIBDIR"
        )
        self.assertTrue(loader_path)
        with patch.dict(
            os.environ,
            {
                "LD_LIBRARY_PATH": loader_path,
                "PALIMPSEST_TOKEN": "synthetic-not-for-child",
            },
        ):
            asyncio.run(asyncio.wait_for(exercise(), timeout=30))

    def test_late_forget_during_binding_is_suppressed_on_direct_and_public_paths(self):
        from unittest.mock import patch

        from palimpsest import holographic

        original = holographic.atomic
        for public in (False, True):
            with self.subTest(public=public):
                fact = remember_verified(
                    self.store, "Juniper | owner | Tess", "fixture"
                )
                self.assertTrue(
                    self.store.bsc_association_recall("Juniper", "owner")["results"]
                )
                fired = False

                def forget(symbol, *args, ident=fact["id"]):
                    nonlocal fired
                    if not fired:
                        fired = True
                        self.store.forget(ident)
                    return original(symbol, *args)

                with patch.object(holographic, "atomic", side_effect=forget):
                    result = (
                        self.service.dispatch(
                            "bsc_association_recall",
                            {"subject": "Juniper", "relation": "owner"},
                        )
                        if public
                        else self.store.bsc_association_recall("Juniper", "owner")
                    )
                self.assertTrue(fired)
                self.assertEqual(result["results"], [])

    def test_benchmark_executable_reports_public_contract_not_semantic_gain(self):
        import json
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "scripts.benchmark_bsc_association"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["queries"], 4)
        self.assertEqual(report["exact_role_result_sets"], 4)
        self.assertEqual(report["unsupported_returned"], 0)
        self.assertFalse(report["semantic_gain_measured"])
        self.assertEqual(report["lifecycle_after_forget"], [])
