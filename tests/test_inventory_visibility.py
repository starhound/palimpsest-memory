"""Principal-aware inventory through real authenticated Service/HTTP/viewer."""

import contextlib
import http.cookiejar
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from adapters.http_admission import BoundedHTTPServer as ThreadingHTTPServer
from pathlib import Path

from adapters.global_http import APIHandler
from adapters.local_ui import Backend, Viewer
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class InventoryVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(
            Path(self.tmp.name) / "memory.db",
            namespace="inventory-lab",
            workspace="lab",
        )
        self.service = Service(self.store, require_principal=True)
        self.service.security.provision(
            "alice", "browser", "lab", "agent", token="synthetic-alice"
        )
        self.principal = self.service.security.authenticate("synthetic-alice")
        self.public = self.store.remember("Cobalt public unreviewed note.", "fixture")
        self.own = self.store.remember(
            "Cobalt own private note.",
            "fixture",
            visibility="private",
            owner_agent="alice",
            owner_deployment="browser",
        )
        self.foreign = self.store.remember(
            "Cobalt foreign private note.",
            "fixture",
            visibility="private",
            owner_agent="bob",
            owner_deployment="browser",
        )

    def test_authenticated_service_inventory_excludes_another_owners_private_record(
        self,
    ):
        out = self.service.dispatch("list_facts", {}, principal=self.principal)
        self.assertEqual(
            {r["id"] for r in out["results"]}, {self.public["id"], self.own["id"]}
        )
        self.assertNotIn(self.foreign["content"], json.dumps(out))
        self.assertEqual(
            next(r for r in out["results"] if r["id"] == self.public["id"])[
                "provenance_status"
            ],
            "legacy",
        )

    @contextlib.contextmanager
    def client(self):
        handler = type(
            "InventoryFixtureAPI",
            (APIHandler,),
            {"service": self.service, "security": self.service.security},
        )
        engine = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        backend = Backend(
            "http://127.0.0.1:" + str(engine.server_port), "synthetic-alice"
        )
        viewer = Viewer(0, backend, Path(self.tmp.name) / "login-code")
        servers = [engine, viewer]
        threads = [threading.Thread(target=s.serve_forever) for s in servers]
        for thread in threads:
            thread.start()
        client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

        def call(body, path="/api/memories"):
            req = urllib.request.Request(
                "http://127.0.0.1:" + str(viewer.server_port) + path,
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "X-Palimpsest-UI": "1"},
            )
            try:
                response = client.open(req, timeout=5)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                return response.status, json.load(response)

        try:
            yield call, viewer, backend
        finally:
            for server, thread in reversed(list(zip(servers, threads, strict=True))):
                server.shutdown()
                server.server_close()
                thread.join(5)
                self.assertFalse(thread.is_alive(), "fixture did not stop")

    def test_direct_store_visibility_matches_authorized_inspection_and_local_export(
        self,
    ):
        fixtures = [self.public, self.own, self.foreign]
        for visibility, agent, deployment in [
            ("workspace", "bob", "browser"),
            ("agent", "alice", "browser"),
            ("agent", "bob", "browser"),
            ("private", "alice", "other"),
            ("agent", "alice", "other"),
        ]:
            fixtures.append(
                self.store.remember(
                    "Cobalt " + visibility + " " + agent + " " + deployment + " note.",
                    "fixture",
                    visibility=visibility,
                    owner_agent=agent,
                    owner_deployment=deployment,
                )
            )
        expected = set()
        for row in fixtures:
            try:
                self.store.inspect(row["id"], principal=self.principal)
            except ValueError:
                continue
            expected.add(row["id"])
        self.assertEqual(
            {r["id"] for r in self.store.list_facts(principal=self.principal)}, expected
        )
        self.assertEqual(
            {r["id"] for r in self.store.list_facts()},
            {r["id"] for r in fixtures},
            "trusted filesystem export remains complete",
        )
        other = Store(self.store._path, namespace="inventory-lab", workspace="other")
        other.remember("Cobalt other workspace note.", "fixture")
        foreign = Store(self.store._path, namespace="other-namespace", workspace="lab")
        foreign.remember("Cobalt other namespace note.", "fixture")
        self.store.remember("Cobalt canary note.", "canary")
        gone = self.store.remember("Cobalt deleted note.", "fixture")
        self.store.forget(gone["id"])
        self.assertEqual(
            {r["id"] for r in self.store.list_facts(principal=self.principal)}, expected
        )

    def test_same_workspace_other_principal_sees_only_their_own_private_records(self):
        self.service.security.provision(
            "bob", "browser", "lab", "agent", token="synthetic-bob"
        )
        bob = self.service.security.authenticate("synthetic-bob")
        result = self.service.dispatch("list_facts", {}, principal=bob)
        self.assertEqual(
            {r["id"] for r in result["results"]},
            {self.public["id"], self.foreign["id"]},
        )
        self.assertNotIn(self.own["content"], json.dumps(result))
        self.assertEqual(len(self.store.list_facts()), 3)

    def test_foreign_workspace_and_unauthenticated_remote_inventory_are_refused(self):
        from dataclasses import replace

        from contracts.operations import REGISTRY

        self.assertEqual(REGISTRY["list_facts"].principal_arg, "principal")
        with self.assertRaises(PermissionError):
            self.store.list_facts(
                principal=replace(self.principal, workspace="foreign")
            )
        with self.assertRaises(PermissionError):
            self.service.dispatch("list_facts", {})
        with self.assertRaises(PermissionError):
            self.service.dispatch(
                "list_facts", {}, principal=replace(self.principal, workspace="foreign")
            )

    def test_graph_expires_stale_inventory_but_unknown_detail_does_not(self):
        with self.client() as (call, viewer, backend):
            self.assertEqual(call({"code": viewer.code}, "/api/login")[0], 200)
            self.assertEqual(call({})[1]["total"], 2)
            new = remember_verified(self.store, "New authorized evidence", "fixture")
            self.assertNotIn(new["id"], {r["id"] for r in viewer.inventory.rows})
            # Merely guessing an unlisted ID does not refresh/read the provider.
            original_rows = viewer.inventory.rows
            self.assertEqual(call({"id": new["id"]}, "/api/memory")[0], 400)
            self.assertIs(viewer.inventory.rows, original_rows)
            status, graph = call({"query": "", "overview_page": 1}, "/api/brain-map")
            self.assertEqual(status, 200)
            self.assertIn(new["id"], {n.get("memory_id") for n in graph["nodes"]})
            self.assertIsNone(viewer.inventory.rows)
            status, out = call({"id": new["id"]}, "/api/memory")
            self.assertEqual(status, 200)
            self.assertEqual(out["record"]["content"], new["content"])
            self.assertEqual(call({"id": self.foreign["id"]}, "/api/memory")[0], 400)
            self.assertNotIn(self.foreign["id"], {r["id"] for r in viewer.inventory.rows})

    def test_real_authenticated_http_viewer_excludes_private_content_and_count(self):
        with self.client() as (call, viewer, backend):
            self.assertEqual(call({})[0], 401)
            self.assertEqual(call({"code": viewer.code}, "/api/login")[0], 200)
            direct = backend.read("list_facts", {})
            self.assertEqual(
                {r["id"] for r in direct["results"]},
                {self.public["id"], self.own["id"]},
            )
            status, out = call({})
            self.assertEqual(status, 200)
            self.assertEqual(out["total"], 2)
            self.assertEqual(
                {r["id"] for r in out["items"]}, {self.public["id"], self.own["id"]}
            )
            self.assertNotIn(self.foreign["content"], json.dumps(out))
            self.assertNotIn(self.foreign["id"], json.dumps(out))
            self.assertEqual(call({"id": self.foreign["id"]}, "/api/memory")[0], 400)
            status, detail = call({"id": self.own["id"]}, "/api/memory")
            self.assertEqual(status, 200)
            self.assertEqual(detail["record"]["content"], self.own["content"])
            status, overview = call({}, "/api/overview")
            self.assertEqual(status, 200)
            self.assertEqual(overview["inventory"]["total_active"], 2)
            self.assertEqual(
                overview["inventory"]["by_visibility"], {"global": 1, "private": 1}
            )
            self.assertEqual(call({"workspace": "foreign"})[0], 400)
            self.assertEqual(call({}, "/api/logout")[0], 200)
            self.assertEqual(call({})[0], 401)
