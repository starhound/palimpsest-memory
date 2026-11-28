"""Public compatibility discovery is structural, never retrieval admission."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class SearchCapabilityTests(unittest.TestCase):
    def test_offline_cli_inventory_never_opens_configured_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "absent" / "memory.db"
            run = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "palimpsest.cli",
                    "--db",
                    str(path),
                    "search-capabilities",
                ],
                env={**os.environ, "PYTHONPATH": "."},
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            result = json.loads(run.stdout)
            self.assertEqual(result["version"], "search-capabilities-v1")
            self.assertEqual(
                set(result["operations"]), {"search", "search_hybrid", "search_page"}
            )
            self.assertFalse(result["query_validated"])
            self.assertFalse(result["authorization_granted"])
            self.assertLess(len(run.stdout.encode()), 16384)
            self.assertFalse(path.parent.exists())

    def test_authenticated_service_http_and_mcp_discover_same_inventory(self):
        import asyncio
        import threading
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        from adapters import palimpsest_mcp
        from adapters.global_http import serve
        from palimpsest.search_capabilities import capabilities

        with tempfile.TemporaryDirectory() as tmp:
            server = serve(Path(tmp) / "engine.db", "127.0.0.1", 0, "fixture-token")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(thread.join, 5)
            self.addCleanup(server.shutdown)
            expected = capabilities()
            url = "http://127.0.0.1:" + str(server.server_port) + "/v1/dispatch"
            body = json.dumps({"operation": "search_capabilities", "args": {}}).encode()
            request = urllib.request.Request(
                url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer fixture-token",
                },
            )
            try:
                response = urllib.request.urlopen(request, timeout=5)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                payload = json.load(response)
                self.assertEqual(response.status, 200, payload)
                self.assertEqual(payload["result"], expected)
            with self.assertRaises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(
                    urllib.request.Request(
                        url, data=body, headers={"Content-Type": "application/json"}
                    ),
                    timeout=5,
                )
            refused.exception.close()
            self.assertEqual(refused.exception.code, 401)
            service = server.RequestHandlerClass.service
            principal = service.security.authenticate("fixture-token")
            self.assertEqual(
                service.dispatch("search_capabilities", {}, principal=principal),
                expected,
            )

            class BoundService:
                def dispatch(self, operation, args):
                    return service.dispatch(operation, args, principal=principal)

            async def mcp():
                tools = await palimpsest_mcp.mcp.list_tools()
                tool = next(t for t in tools if t.name == "memory_search_capabilities")
                self.assertTrue(tool.annotations.readOnlyHint)
                self.assertEqual(tool.inputSchema["properties"], {})
                with patch.object(
                    palimpsest_mcp, "get_service", return_value=BoundService()
                ):
                    result = await palimpsest_mcp.mcp.call_tool(
                        "memory_search_capabilities", {}
                    )
                return result

            result = asyncio.run(mcp())
            text = result[0][0].text if isinstance(result, tuple) else result[0].text
            self.assertEqual(json.loads(text), expected)

    def test_structural_client_checks_match_actual_service_policy_combinations(self):
        import itertools

        from palimpsest import search_capabilities as module
        from palimpsest.service import Service
        from palimpsest.store import Store

        self.assertTrue(
            callable(getattr(module, "check_combination", None)),
            "missing conservative client check",
        )
        policies = {
            "relationship_policy": {},
            "diversity_policy": {},
            "normalization_policy": {"language": "fr", "terms": ["café"]},
            "typo_policy": {"terms": ["databse"]},
            "expansion_policy": {
                "version": "query-expansion-v1",
                "aliases": ["postgres-engine"],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            service = Service(Store(Path(tmp) / "engine.db"))
            for operation in ("search", "search_hybrid", "search_page"):
                for count in range(6):
                    for chosen in itertools.combinations(policies, count):
                        with self.subTest(operation=operation, chosen=chosen):
                            query = "database postgres café databse"
                            args = {"query": query, **{k: policies[k] for k in chosen}}
                            decision = module.check_combination(operation, list(chosen))
                            expected = count <= (0 if operation == "search_page" else 1)
                            self.assertIs(decision["structurally_supported"], expected)
                            self.assertFalse(decision["query_validated"])
                            if expected:
                                service.dispatch(operation, args)
                            else:
                                with self.assertRaises(ValueError) as refused:
                                    service.dispatch(operation, args)
                                self.assertEqual(
                                    getattr(
                                        refused.exception, "code", "invalid_request"
                                    ),
                                    decision["refusal_code"],
                                )
            self.assertFalse(
                module.check_combination("search", ["unknown_policy"])[
                    "structurally_supported"
                ]
            )
            self.assertFalse(
                module.check_combination("unknown", [])["structurally_supported"]
            )
            for features in (
                ["overlap_start", "overlap_end", "as_of"],
                ["overlap_start", "overlap_end", "relationship_policy"],
            ):
                self.assertFalse(
                    module.check_combination("search", features)[
                        "structurally_supported"
                    ]
                )
            self.assertTrue(
                module.check_combination("search", ["overlap_start", "overlap_end"])[
                    "structurally_supported"
                ]
            )
            self.assertTrue(
                module.check_combination(
                    "search_hybrid", ["as_of", "diversity_policy"]
                )["structurally_supported"]
            )

    def test_all_supported_policy_versions_and_independent_inventory_are_truthful(self):
        from palimpsest.result_diversity import (
            INVENTORY_VERSION,
            LEGACY_VERSION,
            MODIFIER_VERSION,
            VERSION,
        )
        from palimpsest.search_capabilities import capabilities

        first = capabilities()
        from palimpsest.service import Service
        from palimpsest.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            service = Service(Store(Path(tmp) / "engine.db"))
            for version in (
                LEGACY_VERSION,
                VERSION,
                MODIFIER_VERSION,
                INVENTORY_VERSION,
            ):
                for operation in ("search", "search_hybrid"):
                    service.dispatch(
                        operation,
                        {
                            "query": "archive record",
                            "diversity_policy": {"version": version},
                        },
                    )
        self.assertEqual(
            first["policies"]["diversity_policy"]["versions"],
            [LEGACY_VERSION, VERSION, MODIFIER_VERSION, INVENTORY_VERSION],
        )
        first["operations"]["search"]["supported_policy_sets"].clear()
        self.assertTrue(capabilities()["operations"]["search"]["supported_policy_sets"])

    def test_cli_search_help_is_derived_from_versioned_compatibility_metadata(self):
        run = subprocess.run(
            [sys.executable, "-m", "palimpsest.cli", "search", "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("search-capabilities-v1", run.stdout)
        self.assertIn("at most one", run.stdout)

    def test_open_ended_intervals_match_real_dispatch_not_assumed_closed_bounds(self):
        from palimpsest.search_capabilities import capabilities, check_combination
        from palimpsest.service import Service
        from palimpsest.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            service = Service(Store(Path(tmp) / "engine.db"))
            for operation in ("search", "search_hybrid"):
                for fields in (
                    ["overlap_start"],
                    ["overlap_end"],
                    ["overlap_start", "overlap_end"],
                ):
                    values = {
                        k: (
                            "2026-01-01T00:00:00Z"
                            if k == "overlap_start"
                            else "2026-02-01T00:00:00Z"
                        )
                        for k in fields
                    }
                    service.dispatch(operation, {"query": "archive record", **values})
                    self.assertTrue(
                        check_combination(operation, fields)["structurally_supported"]
                    )
                self.assertFalse(
                    capabilities()["operations"][operation][
                        "interval_requires_both_bounds"
                    ]
                )

    def test_real_tcp_mcp_initialize_list_call_refuses_scope_and_revoked_bearer(self):
        from palimpsest.search_capabilities import capabilities
        from tests import test_hermes_bsc_sequence as sequence

        fixture = sequence.HermesSequenceTransportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reader = fixture.provider("capability-reader")
        self.assertTrue(reader._ready)
        listed = reader._rpc("tools/list", {}, retry=False)
        self.assertIn(
            "memory_search_capabilities", {t["name"] for t in listed["tools"]}
        )
        raw = reader._rpc(
            "tools/call",
            {"name": "memory_search_capabilities", "arguments": {}},
            retry=False,
        )
        self.assertFalse(raw.get("isError", False), raw)
        payload = raw.get("structuredContent") or json.loads(raw["content"][0]["text"])
        self.assertEqual(payload, capabilities())
        refused = reader._rpc(
            "tools/call",
            {
                "name": "memory_search_capabilities",
                "arguments": {"workspace": "foreign"},
            },
            retry=False,
        )
        self.assertTrue(refused["isError"])
        with fixture.store._connection() as db:
            ident = db.execute(
                "SELECT c.id FROM credentials c JOIN principals p ON p.id=c.principal_id WHERE p.agent='reader'"
            ).fetchone()[0]
        fixture.service.security.provision(
            "administrator", "synthetic", "pilot", "admin", token="fixture-admin"
        )
        fixture.service.security.revoke(
            ident, actor=fixture.service.security.authenticate("fixture-admin")
        )
        from urllib.error import HTTPError

        with self.assertRaises(HTTPError) as refused_auth:
            reader._rpc(
                "tools/call",
                {"name": "memory_search_capabilities", "arguments": {}},
                retry=False,
            )

        self.assertEqual(refused_auth.exception.code, 401)

    def test_inventory_has_no_memory_or_scope_and_does_not_change_eligible_recall(self):
        from palimpsest.search_capabilities import capabilities, check_combination
        from palimpsest.service import Service
        from palimpsest.store import Store
        from tests.retention_fixtures import remember_verified

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(
                Path(tmp) / "engine.db",
                namespace="PRIVATE_SCOPE_SENTINEL",
                workspace="PRIVATE_WORKSPACE_SENTINEL",
            )
            service = Service(store)
            visible = remember_verified(
                store, "Cedar database backup owner is Nia", "PRIVATE_SOURCE_SENTINEL"
            )
            secret = store.remember(
                "PRIVATE_SECRET_SENTINEL", "synthetic:negative", category="secret"
            )
            before = service.dispatch("search", {"query": "Cedar database backup"})
            self.assertIn(visible["id"], [r["id"] for r in before["results"]])
            inventory = service.dispatch("search_capabilities", {})
            self.assertEqual(inventory, capabilities())
            wire = json.dumps(inventory)
            for private in (
                store.namespace,
                store.workspace,
                visible["id"],
                secret["id"],
                "PRIVATE_SOURCE_SENTINEL",
                "PRIVATE_SECRET_SENTINEL",
            ):
                self.assertNotIn(private, wire)
            self.assertEqual(
                service.dispatch("search", {"query": "Cedar database backup"}), before
            )
            self.assertEqual(
                service.dispatch("search", {"query": "PRIVATE_SECRET_SENTINEL"})[
                    "results"
                ],
                [],
            )
            for features in (
                iter(["as_of"]),
                ["as_of"] * 9,
                [True],
                ["as_of", "as_of"],
            ):
                self.assertFalse(
                    check_combination("search", features)["structurally_supported"]
                )
