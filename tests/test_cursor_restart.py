"""Typed explicit restart boundaries, never automatic cursor recovery."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts.operations import AuthorizationError
from palimpsest.identity import Identity
from palimpsest.search_pagination import CursorError
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class CursorRestartTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ,
            {
                "PALIMPSEST_EMBEDDING_ENABLED": "0",
                "PALIMPSEST_MEMORY_BACKEND": "deterministic",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "memory.db"
        self.store = Store(self.path, namespace="restart", workspace="w")
        self.service = Service(self.store, require_principal=True)
        self.actor = Identity("reader", "test", "w")
        self.facts = [
            remember_verified(
                self.store,
                "Cedar backup phase " + str(i),
                "SOURCE_PRIVATE_SENTINEL",
                t_valid="2000-01-01T00:00:00Z",
            )
            for i in range(4)
        ]
        self.args = {
            "query": "Cedar backup",
            "limit": 2,
            "as_of": "2020-01-01T00:00:00+00:00",
            "prefetch": True,
            "resolve": False,
        }

    def page(self, **changes):
        return self.service.dispatch(
            "search_page", {**self.args, **changes}, principal=self.actor
        )

    def test_mutation_refusal_preserves_only_validated_request_for_explicit_restart(
        self,
    ):
        first = self.page()
        self.store.forget(self.facts[0]["id"], principal=self.actor)
        with self.assertRaises(CursorError) as caught:
            self.page(cursor=first["next_cursor"])
        self.assertTrue(
            hasattr(caught.exception, "restart"),
            "cursor_invalid lacks typed explicit restart guidance",
        )
        restart = caught.exception.restart
        self.assertEqual(
            restart,
            {
                "version": "cursor-restart-v1",
                "action": "restart_search",
                "operation": "search_page",
                "args": self.args,
                "parameters_source": "current_validated_request",
                "snapshot_parameters_recovered": False,
                "discard_previous_results": True,
                "continuation": False,
                "automatic_retry": False,
            },
        )
        encoded = json.dumps(restart)
        for forbidden in (
            first["next_cursor"],
            "SOURCE_PRIVATE_SENTINEL",
            self.facts[0]["id"],
            "reader",
            "secret",
        ):
            self.assertNotIn(forbidden, encoded)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM search_page_snapshots").fetchone()[0],
                1,
                "refusal must not materialize a replacement snapshot",
            )

    def test_explicit_new_search_is_not_continuation_or_merged_old_results(self):
        first = self.page()
        self.assertEqual(
            first.get("snapshot_transition"),
            "new_snapshot",
            "first page is not explicitly distinguished from continuation",
        )
        continuation = self.page(cursor=first["next_cursor"])
        self.assertEqual(continuation["snapshot_transition"], "continuation")
        self.store.forget(self.facts[0]["id"], principal=self.actor)
        with self.assertRaises(CursorError) as caught:
            self.page(cursor=first["next_cursor"])
        restart = caught.exception.restart
        fresh = self.service.dispatch(
            restart["operation"], restart["args"], principal=self.actor
        )
        self.assertEqual(fresh["snapshot_transition"], "new_snapshot")
        rows = fresh["results"]
        while fresh["next_cursor"]:
            fresh = self.page(cursor=fresh["next_cursor"])
            rows += fresh["results"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({r["id"] for r in rows}), 3)
        self.assertNotIn(self.facts[0]["id"], {r["id"] for r in rows})

    def test_expiry_tampering_and_changed_queries_never_recover_old_query(self):
        from palimpsest import search_pagination as paging

        first = self.page()
        changed = {
            **self.args,
            "query": "Literal new query",
            "limit": 1,
            "as_of": None,
            "prefetch": False,
            "resolve": True,
        }
        with self.assertRaises(CursorError) as caught:
            self.page(**changed, cursor=first["next_cursor"])
        self.assertEqual(caught.exception.restart["args"], changed)
        for cursor in ("CURSOR_SECRET_SENTINEL", first["next_cursor"] + "x", "x" * 161):
            with self.subTest(cursor=cursor), self.assertRaises(CursorError) as caught:
                self.page(cursor=cursor)
            self.assertEqual(caught.exception.restart["args"], self.args)
            self.assertNotIn(cursor, json.dumps(caught.exception.restart))
        with patch.object(
            paging.time, "time", return_value=first["snapshot_expires_at"] + 1
        ):
            with self.assertRaises(CursorError) as caught:
                self.page(cursor=first["next_cursor"])
        self.assertEqual(caught.exception.restart["args"], self.args)

    def test_revocation_has_no_restart_guidance_even_for_cached_principal(self):
        issued = self.service.security.provision(
            "authenticated", "test", "w", "admin", token="TEST_BEARER"
        )
        principal = self.service.security.authenticate(issued["token"])
        first = self.service.dispatch("search_page", self.args, principal=principal)
        self.service.security.revoke(issued["credential_id"], actor=principal)
        with self.assertRaises(AuthorizationError) as caught:
            self.service.dispatch(
                "search_page",
                {**self.args, "cursor": first["next_cursor"]},
                principal=principal,
            )
        self.assertFalse(hasattr(caught.exception, "restart"))

    def test_guidance_bound_preserves_maximum_escaped_multibyte_query(self):
        query = "文" * 2000 + "\x01" * 2000
        with self.assertRaises(CursorError) as caught:
            self.page(query=query, cursor="bad")
        restart = caught.exception.restart
        self.assertEqual(restart["args"]["query"], query)
        self.assertLessEqual(
            len(json.dumps(restart, sort_keys=True, separators=(",", ":")).encode()),
            65536,
        )

    def test_oversized_literal_timestamp_omits_all_args_instead_of_truncating_them(
        self,
    ):
        as_of = "2020-01-01T00:00:00." + "0" * 70000 + "Z"
        with self.assertRaises(CursorError) as caught:
            self.page(as_of=as_of, cursor="bad")
        restart = caught.exception.restart
        self.assertEqual(restart["action"], "resubmit_search_parameters")
        self.assertIsNone(restart["args"])
        self.assertLessEqual(
            len(json.dumps(restart, sort_keys=True, separators=(",", ":")).encode()),
            65536,
        )
        self.assertNotIn(as_of, json.dumps(restart))

    def test_initial_work_refusal_does_not_offer_a_looping_restart(self):
        from palimpsest import search_pagination as paging

        with (
            patch.object(paging, "MAX_VM_STEPS", 0),
            self.assertRaises(CursorError) as caught,
        ):
            self.page()
        self.assertNotIn("restart", caught.exception.as_error())


class CursorRestartTransportTests(unittest.TestCase):
    def test_real_authenticated_mcp_http_cli_preserve_restart_parameter_source(self):
        import subprocess
        import sys
        import threading
        import time
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        from adapters.global_http import serve
        from tests import test_hermes_bsc_sequence as sequence

        fixture = sequence.HermesSequenceTransportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        rows = [
            remember_verified(
                fixture.store,
                "Cedar backup phase " + str(i),
                "SOURCE_PRIVATE_SENTINEL",
                t_valid="2000-01-01T00:00:00Z",
            )
            for i in range(4)
        ]
        provider = fixture.provider("cursor-restart-reader")
        self.assertTrue(provider._ready)
        tools = provider._rpc("tools/list", {}, retry=False)
        self.assertIn("memory_search_page", {t["name"] for t in tools["tools"]})
        args = {
            "query": "Cedar backup",
            "limit": 2,
            "as_of": None,
            "prefetch": False,
            "resolve": True,
        }

        def mcp(arguments):
            return json.loads(
                provider.handle_tool_call("memory_search_page", arguments)
            )

        first = mcp(args)
        self.assertEqual(len(first["results"]), 2)
        fixture.store.forget(rows[0]["id"], principal=fixture.actor)
        start = time.monotonic()
        mcp_error = mcp({**args, "cursor": first["next_cursor"]})["error"]
        elapsed_ms = (time.monotonic() - start) * 1000
        with patch.dict(os.environ, {"PALIMPSEST_NAMESPACE": "native-sequence"}):
            server = serve(
                fixture.path,
                "127.0.0.1",
                0,
                "fixture-reader",
                agent="reader",
                deployment="synthetic",
                workspace="pilot",
            )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()

        def stop():
            server.shutdown()
            thread.join(10)
            server.server_close()
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop)

        def http(arguments, token="fixture-reader"):
            req = Request(
                f"http://127.0.0.1:{server.server_port}/v1/dispatch",
                data=json.dumps(
                    {"operation": "search_page", "args": arguments}
                ).encode(),
                headers={
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                },
            )
            try:
                with urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                with exc:
                    return exc.code, json.load(exc)

        status, http_error = http({**args, "cursor": first["next_cursor"]})
        self.assertEqual(status, 409)
        command = [
            sys.executable,
            "-m",
            "palimpsest.cli",
            "--db",
            str(fixture.path),
            "--namespace",
            "native-sequence",
            "--workspace",
            "pilot",
            "search-page",
            "Cedar backup",
            "--limit",
            "2",
            "--cursor",
            "CURSOR_SECRET_SENTINEL",
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        errors = {"mcp": mcp_error, "http": http_error["error"]}
        try:
            errors["cli"] = json.loads(result.stderr)["error"]
        except (ValueError, KeyError):
            errors["cli"] = {"legacy_stderr": result.stderr}
        self.assertEqual(
            [name for name, value in errors.items() if "restart" not in value],
            [],
            "public adapters dropped typed cursor restart guidance",
        )
        expected = errors["mcp"]["restart"]
        self.assertEqual(expected["args"], args)
        self.assertEqual(
            expected["parameters_source"], "client_retained_original_request"
        )
        self.assertTrue(expected["snapshot_parameters_recovered"])
        server_expected = {
            **expected,
            "parameters_source": "current_validated_request",
            "snapshot_parameters_recovered": False,
        }
        self.assertEqual(errors["http"]["restart"], server_expected)
        self.assertEqual(errors["cli"]["restart"], server_expected)
        for error in errors.values():
            self.assertEqual(error["code"], "cursor_invalid")
            self.assertNotIn("results", error)
            for forbidden in (
                "fixture-reader",
                "CURSOR_SECRET_SENTINEL",
                first["next_cursor"],
                "SOURCE_PRIVATE_SENTINEL",
                rows[0]["id"],
            ):
                self.assertNotIn(forbidden, json.dumps(error))
        status, unauthorized = http(
            {**args, "cursor": first["next_cursor"]}, token="wrong"
        )
        self.assertEqual(status, 401)
        self.assertNotIn("restart", unauthorized["error"])
        status, foreign = http({**args, "cursor": "bad", "workspace": "other"})
        self.assertEqual(status, 403)
        self.assertNotIn("restart", foreign["error"])
        fresh = mcp(expected["args"])
        self.assertEqual(fresh["snapshot_transition"], "new_snapshot")
        self.assertEqual(fresh["snapshot_result_count"], 3)
        print(
            "CURSOR_RESTART_OBSERVATION "
            + json.dumps(
                {
                    "version": "cursor-restart-transport-v1",
                    "samples": 1,
                    "mcp_loopback_refusal_ms": round(elapsed_ms, 3),
                    "guidance_utf8_bytes": len(
                        json.dumps(
                            expected, sort_keys=True, separators=(",", ":")
                        ).encode()
                    ),
                    "http_mcp_cli_common_restart_contract_parity": True,
                    "parameter_source_distinguished": True,
                    "automatic_retry": False,
                    "model_gain_measured": False,
                },
                sort_keys=True,
            )
        )
