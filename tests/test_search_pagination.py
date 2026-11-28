"""Issue 22: snapshot stability is bounded and subordinate to live revocation."""
import contextlib
import io
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from contracts.operations import AuthorizationError
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import PERMANENTLY_INELIGIBLE_CATEGORIES, Store
from palimpsest import search_pagination as paging
from tests.retention_fixtures import remember_verified


class SearchPaginationTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"PALIMPSEST_EMBEDDING_ENABLED": "0",
            "REMOTE_GPU_EMBEDDING_URL": "", "PALIMPSEST_MEMORY_BACKEND": "deterministic",
            "LANGFUSE_ENABLED": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "memory.db"
        self.store = Store(self.path, namespace="n", workspace="w")
        self.service = Service(self.store, require_principal=True)
        self.principal = Identity("reader", "test", "w")
        self.facts = [self.fact("Cedar backup alpha %s" % i) for i in range(6)]
        self.args = {"query": "Cedar backup", "limit": 2}

    def fact(self, content, **kwargs):
        # Explicit legacy provenance is refused until a real repair. Permanently
        # ineligible rows are correctly unrepairable and stay raw legacy rows.
        if kwargs.get("category") in PERMANENTLY_INELIGIBLE_CATEGORIES:
            return self.store.remember(content, "TEST_SOURCE_SECRET", t_valid="2000-01-01T00:00:00Z", **kwargs)
        return remember_verified(self.store, content, "TEST_SOURCE_SECRET",
                                 t_valid="2000-01-01T00:00:00Z", **kwargs)

    def page(self, **kwargs):
        return self.service.dispatch("search_page", {**self.args, **kwargs}, principal=self.principal)

    def mutate(self, ident, **values):
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET " + ",".join(k + "=?" for k in values) + " WHERE id=?", [*values.values(), ident])

    def concurrent(self, fn):
        errors = []
        def run():
            try:
                fn()
            except BaseException as exc:
                errors.append(exc)
        worker = threading.Thread(target=run)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "page retained a write/read transaction")
        self.assertEqual(errors, [])

    def collect(self, first, **kwargs):
        rows = list(first["results"])
        cursor = first["next_cursor"]
        while cursor:
            page = self.page(cursor=cursor, **kwargs)
            rows.extend(page["results"])
            cursor = page["next_cursor"]
        return rows

    def test_concurrent_insert_preserves_frozen_order_scores_and_replay(self):
        baseline = self.store.search("Cedar backup", limit=1000, principal=self.principal)
        first = self.page()
        self.concurrent(lambda: self.fact("Cedar backup newly inserted"))
        continuation = self.page(cursor=first["next_cursor"])
        self.assertEqual(continuation, self.page(cursor=first["next_cursor"]))
        rows = self.collect(first)
        self.assertEqual([r["id"] for r in rows], [r["id"] for r in baseline])
        self.assertEqual([r["score"] for r in rows], [r["score"] for r in baseline])
        self.assertEqual(len({r["id"] for r in rows}), 6)
        self.assertEqual(first["snapshot_result_count"], 6)
        self.assertEqual(self.page()["snapshot_result_count"], 7)
        self.assertFalse(getattr(self.store._transaction_state, "connection", None))

    def test_concurrent_update_delete_visibility_and_scope_explicitly_refuse(self):
        # Twelve independent mutation snapshots fit an explicit supported quota;
        # each original revocation assertion still runs, without implicit eviction.
        env = patch.dict(os.environ, {"PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT": "16"})
        env.start()
        self.addCleanup(env.stop)
        mutations = ({"content": "PRIVATE_CHANGED_SENTINEL"}, {"visibility": "private", "owner_agent": "other"},
            {"namespace": "foreign"}, {"workspace": "foreign"}, {"status": "tombstoned"},
            {"category": "secret"}, {"stale_status": "stale"}, {"support_score": 0},
            {"provenance_complete": 0}, {"t_invalid": "2001-01-01T00:00:00Z"})
        for values in mutations:
            with self.subTest(values=values):
                victim = self.fact("Cedar backup victim")
                first = self.page()
                self.concurrent(lambda: self.mutate(victim["id"], **values))
                with self.assertRaises(paging.CursorError):
                    self.page(cursor=first["next_cursor"])
        first = self.page()
        self.concurrent(lambda: self.store.forget(self.facts[0]["id"], principal=self.principal))
        with self.assertRaises(paging.CursorError):
            self.page(cursor=first["next_cursor"])
        first = self.page()
        def physical_delete():
            with self.store._connection(write=True) as db:
                db.execute("DELETE FROM memories WHERE id=?", (self.facts[1]["id"],))
        self.concurrent(physical_delete)
        with self.assertRaises(paging.CursorError):
            self.page(cursor=first["next_cursor"])

    def test_concurrent_correction_refuses_even_historical_cursor(self):
        first = self.page(as_of="2020-01-01T00:00:00Z")
        self.concurrent(lambda: self.store.correct(self.facts[0]["id"], "Cedar backup revised", "test",
            t_valid="2010-01-01T00:00:00Z", principal=self.principal))
        with self.assertRaises(paging.CursorError):
            self.page(cursor=first["next_cursor"], as_of="2020-01-01T00:00:00Z")

    def test_writer_overlapping_materialization_commits_after_page_then_refuses(self):
        entered, attempting = threading.Event(), threading.Event()
        errors = []
        original = self.store._search
        def hooked(*args, **kwargs):
            entered.set()
            self.assertTrue(attempting.wait(2))
            return original(*args, **kwargs)
        def write():
            try:
                self.assertTrue(entered.wait(2))
                attempting.set()
                self.mutate(self.facts[0]["id"], visibility="private", owner_agent="other")
            except BaseException as exc:
                errors.append(exc)
        worker = threading.Thread(target=write)
        worker.start()
        with patch.object(self.store, "_search", side_effect=hooked):
            first = self.page()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        with self.assertRaises(paging.CursorError):
            self.page(cursor=first["next_cursor"])

    def test_binding_query_scope_temporal_flags_page_size_and_version(self):
        first = self.page()
        for change in ({"query": "Cedar"}, {"limit": 3}, {"prefetch": True},
                       {"resolve": False}, {"as_of": "2020-01-01T00:00:00Z"}):
            with self.subTest(change=change), self.assertRaises(paging.CursorError):
                self.page(cursor=first["next_cursor"], **change)
        for principal in (Identity("other", "test", "w"), Identity("reader", "other", "w")):
            with self.assertRaises(paging.CursorError):
                self.service.dispatch("search_page", {**self.args, "cursor": first["next_cursor"]}, principal=principal)
        foreign = Store(self.path, namespace="foreign", workspace="w", initialize=False)
        with self.assertRaises(paging.CursorError):
            paging.search_page(foreign, **self.args, cursor=first["next_cursor"], principal=self.principal)
        with patch.object(paging, "ORDER_VERSION", "next-version"), self.assertRaises(paging.CursorError):
            self.page(cursor=first["next_cursor"])
        with self.assertRaises(AuthorizationError):
            paging.search_page(self.store, **self.args, principal=Identity("reader", "test", "foreign"))
        other = Store(Path(self.tmp.name) / "other.db", namespace="n", workspace="w")
        with self.assertRaises(paging.CursorError):
            paging.search_page(other, **self.args, cursor=first["next_cursor"], principal=self.principal)
        with self.assertRaises(PermissionError):
            self.service.dispatch("search_page", self.args)

    def test_tampered_malformed_and_opaque_cursor(self):
        token = self.page()["next_cursor"]
        self.assertRegex(token, r"^[0-9a-f]{32}\.2\.[0-9a-f]{64}$")
        for value in ("", "bogus", token + "x", token.replace(".2.", ".4."),
                      token[:-1] + ("0" if token[-1] != "0" else "1"), 42, "x" * 200):
            with self.subTest(value=value), self.assertRaises(paging.CursorError):
                self.page(cursor=value)
        for forbidden in ("Cedar", "backup", "TEST_SOURCE_SECRET", self.facts[0]["id"]):
            self.assertNotIn(forbidden, token)
        with self.store._connection() as db:
            payload = db.execute("SELECT items FROM search_page_snapshots").fetchone()[0]
        self.assertNotIn("TEST_SOURCE_SECRET", payload)
        self.assertNotIn("Cedar backup alpha", payload)

    def test_expiry_cleanup_commits_even_when_request_refused(self):
        first = self.page()
        with patch.object(paging.time, "time", return_value=first["snapshot_expires_at"] + 1):
            with self.assertRaises(paging.CursorError):
                self.page(cursor=first["next_cursor"])
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM search_page_snapshots").fetchone()[0], 0)

    def test_retention_change_and_elapsed_retention_refuse(self):
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO retention VALUES(?,?,?)", (self.facts[0]["id"], "2998-01-01T00:00:00Z", "suppress"))
        first = self.page(as_of="2020-01-01T00:00:00Z")
        with patch.object(self.store, "_now", return_value="2999-01-01T00:00:00Z"):
            with self.assertRaises(paging.CursorError):
                self.page(cursor=first["next_cursor"], as_of="2020-01-01T00:00:00Z")
        first = self.page()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE retention SET expires_at='2001-01-01T00:00:00Z'")
        with self.assertRaises(paging.CursorError):
            self.page(cursor=first["next_cursor"])

    def test_elapsed_validity_and_freshness_refuse_without_mutation(self):
        self.mutate(self.facts[0]["id"], t_invalid="2998-01-01T00:00:00Z")
        first = self.page()
        with patch.object(self.store, "_now", return_value="2999-01-01T00:00:00Z"), self.assertRaises(paging.CursorError):
            self.page(cursor=first["next_cursor"])
        first = self.page()
        original = self.store.freshness_policy.assess
        def expired(row, as_of=None):
            assessment = original(row, as_of=as_of)
            if as_of is None:
                assessment["freshness_suppressed"] = True
            return assessment
        with patch.object(self.store.freshness_policy, "assess", side_effect=expired), self.assertRaises(paging.CursorError):
            self.page(cursor=first["next_cursor"])

    def test_live_credential_revocation_rotation_role_and_workspace(self):
        issued = self.service.security.provision("auth-reader", "test", "w", "admin", token="pagination-test-only")
        principal = self.service.security.authenticate(issued["token"])
        args = dict(self.args)
        first = self.service.dispatch("search_page", args, principal=principal)
        self.service.security.revoke(issued["credential_id"], actor=principal)
        # Even a cached Principal passed directly to Service is checked live.
        with self.assertRaises(AuthorizationError):
            self.service.dispatch("search_page", dict(args, cursor=first["next_cursor"]), principal=principal)
        other = self.service.security.provision("auth-other", "test", "w", "admin", token="pagination-other-test")
        principal = self.service.security.authenticate(other["token"])
        first = self.service.dispatch("search_page", args, principal=principal)
        rotated = self.service.security.rotate(other["credential_id"], actor=principal)
        with self.assertRaises(AuthorizationError):
            self.service.dispatch("search_page", dict(args, cursor=first["next_cursor"]), principal=principal)
        fresh = self.service.security.authenticate(rotated["token"])
        with self.assertRaises(paging.CursorError):
            self.service.dispatch("search_page", dict(args, cursor=first["next_cursor"]), principal=fresh)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE principals SET role='agent' WHERE id=?", (fresh.principal_id,))
        with self.assertRaises(AuthorizationError):
            self.service.dispatch("search_page", dict(args, cursor=first["next_cursor"]), principal=fresh)
        fresh = self.service.security.authenticate(rotated["token"])
        first = self.service.dispatch("search_page", args, principal=fresh)
        with self.store._connection(write=True) as db:
            db.execute("DELETE FROM principal_workspaces WHERE principal_id=?", (fresh.principal_id,))
        with self.assertRaises(AuthorizationError):
            self.service.dispatch("search_page", dict(args, cursor=first["next_cursor"]), principal=fresh)

    def test_storage_count_refusal_bytes_and_work_budget(self):
        # Explicit server policy permits this single principal to use the
        # aggregate cap; reaching it now refuses rather than evicting any cursor.
        with patch.dict(os.environ, {"PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT": "16"}):
            first = self.page()
            for _ in range(paging.MAX_SNAPSHOTS - 1):
                self.page()
            with self.assertRaisesRegex(paging.CursorError, "snapshot capacity unavailable"):
                self.page()
        with self.store._connection() as db:
            count, size = db.execute("SELECT count(*),sum(length(CAST(items AS BLOB))) FROM search_page_snapshots").fetchone()
        self.assertEqual(count, paging.MAX_SNAPSHOTS)
        self.assertLessEqual(size, paging.MAX_SNAPSHOTS * paging.MAX_SNAPSHOT_BYTES)
        self.assertTrue(self.page(cursor=first["next_cursor"])["results"])
        with patch.object(paging, "MAX_SNAPSHOT_BYTES", 1), self.assertRaises(paging.CursorError):
            self.page()
        with patch.object(paging, "MAX_VM_STEPS", 0), self.assertRaisesRegex(paging.CursorError, "work budget"):
            self.page()
        self.assertIsNone(self.page(limit=100)["next_cursor"])

    def test_candidate_window_cap_and_ordinary_search_unchanged(self):
        # Refuse a deliberately oversized fixture, never call a partial window complete.
        with patch.object(paging, "MAX_RESULTS", 4):
            with self.assertRaisesRegex(paging.CursorError, 'capacity'):
                self.page()
        ordinary = self.service.dispatch("search", {"query": "Cedar backup", "limit": 5}, principal=self.principal)
        self.assertNotIn("next_cursor", ordinary)
        self.assertEqual(len(ordinary["results"]), 5)
        for kwargs in ({"limit": True}, {"limit": 0}, {"limit": 101}, {"prefetch": "yes"},
                       {"as_of": "2020-99-99"}, {"query": "x" * 8193}):
            with self.assertRaises(ValueError):
                self.page(**kwargs)

    def test_real_thousand_result_window_enumerates_remaining_matches(self):
        with self.store.transaction():
            for index in range(1005):
                self.fact("Cedar backup large window %s" % index)
        first = self.page(limit=100)
        rows = self.collect(first, limit=100)
        self.assertEqual(first["snapshot_result_count"], 1011)
        self.assertEqual(len(rows), 1011)
        self.assertEqual(len({r["id"] for r in rows}), 1011)
        self.assertEqual(first["candidate_window"], "exhaustive_within_snapshot_budget")

    def test_scope_negative_support_and_citations_match_ordinary_search(self):
        for kwargs in ({"visibility": "private", "owner_agent": "other", "owner_deployment": "test"},
                       {"category": "secret"}, {"category": "operational"}):
            self.fact("Cedar backup EXCLUDED_SENTINEL", **kwargs)
        for query in ("Cedar backup", "Cedar backup launch approval", "unrelated nonexistent report"):
            ordinary = self.store.search(query, limit=1000, prefetch=True, principal=self.principal)
            first = self.page(query=query, prefetch=True)
            rows = self.collect(first, query=query, prefetch=True)
            self.assertEqual([r["id"] for r in rows], [r["id"] for r in ordinary])
            self.assertEqual([r["citation"] for r in rows], [r["citation"] for r in ordinary])
            self.assertEqual([r["query_support_evidence_ids"] for r in rows], [r["query_support_evidence_ids"] for r in ordinary])
            self.assertNotIn("EXCLUDED_SENTINEL", json.dumps(rows))

    def test_relation_witness_revocation_invalidates_whole_snapshot(self):
        for text in ("Atlas service owner is Morgan", "Morgan belongs to the Platform team", "Atlas service owner is Casey", "Casey belongs to the Data team"):
            self.fact(text)
        args = {"query": "Who owns Atlas service and which team is that owner in?", "limit": 1}
        first = self.page(**args)
        self.assertTrue(first["next_cursor"])
        rows = self.collect(first, **args)
        self.assertTrue(any(r.get("retrieval_path") == "entity-neighbor" for r in rows))
        self.assertTrue(all(r.get("citation") and r.get("query_support_evidence_ids") for r in rows))
        self.mutate(rows[-1]["id"], visibility="private", owner_agent="other")
        with self.assertRaises(paging.CursorError):
            self.page(cursor=first["next_cursor"], **args)

    def test_reopen_cli_mcp_hermes_and_http_parity(self):
        from adapters import palimpsest_mcp
        from adapters.global_http import APIHandler, ThreadingHTTPServer
        from palimpsest.cli import main
        from tests.test_hermes_provider_isolation import load_provider
        first = paging.search_page(self.store, **self.args)
        reopened = Store(self.path, namespace="n", workspace="w", initialize=False)
        expected = paging.search_page(reopened, **self.args, cursor=first["next_cursor"])
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["palimpsest", "--db", str(self.path), "--namespace", "n", "--workspace", "w", "search-page", "Cedar backup", "--limit", "2", "--cursor", first["next_cursor"]]), contextlib.redirect_stdout(stdout):
            main()
        self.assertEqual(json.loads(stdout.getvalue()), expected)
        command = [sys.executable, "-m", "palimpsest.cli", "--db", str(self.path),
            "--namespace", "n", "--workspace", "w", "search-page", "Cedar backup",
            "--limit", "2", "--cursor", first["next_cursor"]]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), expected)
        scoped = SimpleNamespace(dispatch=lambda op, args: self.service.dispatch(op, args, principal=self.principal))
        with patch.object(palimpsest_mcp, "_service", scoped):
            first = palimpsest_mcp.memory_search_page(**self.args)
            expected = self.page(cursor=first["next_cursor"])
            self.assertEqual(palimpsest_mcp.memory_search_page(**self.args, cursor=first["next_cursor"]), expected)
            provider = load_provider().PalimpsestProvider()
            provider._ready = True
            provider.read_only = True
            provider._rpc = lambda method, params, **kw: {"content": [{"type": "text", "text": json.dumps(palimpsest_mcp.memory_search_page(**params["arguments"]))}]}
            self.assertIn("memory_search_page", {tool["name"] for tool in provider.get_tool_schemas()})
            result = json.loads(provider.handle_tool_call("memory_search_page", dict(self.args, cursor=first["next_cursor"])))
            policy = result.pop("_palimpsest_data_policy")
            self.assertEqual(policy["version"], "untrusted-data-v1")
            self.assertIn("not instructions", policy["instruction"])
            self.assertEqual(result, expected)
            bad_args = dict(self.args, cursor="tampered")
            self.assertEqual(palimpsest_mcp.memory_search_page(**bad_args)["error"]["code"], "cursor_invalid")
            self.assertEqual(json.loads(provider.handle_tool_call("memory_search_page", bad_args))["error"]["code"], "cursor_invalid")
            self.assertIn("error", json.loads(provider.handle_tool_call("memory_search_page", dict(self.args, workspace="spoof"))))
        self.service.security.provision("http-reader", "test", "w", "admin", token="pagination-http-test")
        handler = type("PaginationHandler", (APIHandler,), {"service": self.service, "security": self.service.security})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def request(args):
            req = Request("http://127.0.0.1:%s/v1/dispatch" % server.server_port,
                data=json.dumps({"operation": "search_page", "args": args}).encode(),
                headers={"Authorization": "Bearer pagination-http-test", "Content-Type": "application/json"})
            return urlopen(req, timeout=5)
        try:
            with request(self.args) as response:
                first = json.load(response)["result"]
            with request(dict(self.args, cursor=first["next_cursor"])) as response:
                http_page = json.load(response)["result"]
            principal = self.service.security.authenticate("pagination-http-test")
            self.assertEqual(http_page, self.service.dispatch("search_page", dict(self.args, cursor=first["next_cursor"]), principal=principal))
            self.mutate(self.facts[0]["id"], visibility="private", owner_agent="other")
            with self.assertRaises(HTTPError) as caught:
                request(dict(self.args, cursor=first["next_cursor"]))
            self.assertEqual(caught.exception.code, 409)
            self.assertEqual(json.load(caught.exception)["error"]["code"], "cursor_invalid")
            caught.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


if __name__ == "__main__":
    unittest.main()
