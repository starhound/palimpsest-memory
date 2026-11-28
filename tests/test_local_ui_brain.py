"""Real scoped graph through the authenticated viewer, not a mocked backend."""

import json
import unittest

from tests import test_local_ui_context
from tests.retention_fixtures import remember_verified


class BrainViewerTests(unittest.TestCase):
    setUp = test_local_ui_context.ProjectContextTests.setUp
    client = test_local_ui_context.ProjectContextTests.client

    def test_graph_proxy_and_inspector_preserve_scope_and_refusals(self):
        with self.client() as (call, viewer, backend, engine):
            store = engine.RequestHandlerClass.service.store
            row = remember_verified(
                store, "Cobalt atlas reviewed project.", "fixture", entities=["Cobalt"]
            )
            store.remember("Cobalt unsupported legacy", "legacy")
            body = {"query": "Cobalt", "include_bsc": True}
            self.assertEqual(call(body, "/api/brain-map")[0], 401)
            self.assertEqual(call({"code": viewer.code}, "/api/login")[0], 200)
            status, out = call(body, "/api/brain-map")
            self.assertEqual(status, 200)
            self.assertEqual(out["version"], "brain-map-v1")
            self.assertEqual(
                [n["memory_id"] for n in out["nodes"] if n["type"] == "memory"],
                [row["id"]],
            )
            self.assertTrue(any(n["type"] == "experimental_bsc" for n in out["nodes"]))
            self.assertFalse(out["live_activity"])
            self.assertNotIn("unsupported legacy", json.dumps(out))
            detail = call({"id": row["id"]}, "/api/memory")
            self.assertEqual(detail[0], 200)
            self.assertEqual(detail[1]["record"]["content"], row["content"])
            status, overview = call({"query": "", "overview_page": 1}, "/api/brain-map")
            self.assertEqual(status, 200)
            self.assertEqual(overview["overview"]["version"], "brain-overview-v1")
            self.assertEqual(overview["overview"]["shown_memories"], 1)
            self.assertNotIn("unsupported legacy", json.dumps(overview))
            for bad in (
                {**body, "workspace": "foreign"},
                {**body, "max_nodes": 200},
                {**body, "include_bsc": 1},
                {"query": None},
                {"query": "", "overview_page": True},
                {"query": "", "overview_page": 0},
                {"query": "", "neighborhood_nodes": 24},
                {**body, "overview_page": 2},
                {"query": "x" * 201},
            ):
                self.assertEqual(call(bad, "/api/brain-map")[0], 400)
            backend._call("forget", {"id": row["id"]})
            self.assertEqual(call({"id": row["id"]}, "/api/memory")[0], 503)
            self.assertEqual(call(body, "/api/brain-map")[1]["counts"]["nodes"], 0)
            self.assertEqual(call({}, "/api/logout")[0], 200)
            self.assertEqual(call(body, "/api/brain-map")[0], 401)

    def test_server_neighborhood_proxy_reauthorizes_and_validates_before_dispatch(self):
        from unittest.mock import patch

        with self.client() as (call, viewer, backend, engine):
            store = engine.RequestHandlerClass.service.store
            row = remember_verified(
                store, "Cobalt linked project", "fixture", entities=["Cobalt"]
            )
            args = {"query": "Cobalt", "neighborhood_nodes": 2}
            self.assertEqual(call(args, "/api/brain-map")[0], 401)
            self.assertEqual(call({"code": viewer.code}, "/api/login")[0], 200)
            status, small = call(args, "/api/brain-map")
            self.assertEqual(status, 200, small)
            self.assertEqual(len(small["nodes"]), 2)
            anchor = small["neighborhood"]["anchor"]
            with patch.object(backend, "read", wraps=backend.read) as read:
                status, larger = call(
                    {**args, "neighborhood_nodes": 24, "anchor_node": anchor},
                    "/api/brain-map",
                )
                self.assertEqual(status, 200, larger)
                forwarded = read.call_args.args[1]
                self.assertEqual(
                    forwarded,
                    {
                        "query": "Cobalt",
                        "include_bsc": False,
                        "limit": 10,
                        "max_nodes": 60,
                        "max_edges": 100,
                        "max_bytes": 12000,
                        "neighborhood_nodes": 24,
                        "anchor_node": anchor,
                    },
                )
                self.assertGreater(len(larger["nodes"]), 2)
                self.assertTrue(
                    {n["id"] for n in small["nodes"]}
                    <= {n["id"] for n in larger["nodes"]}
                )
                for bad in (
                    {**args, "neighborhood_nodes": True},
                    {**args, "neighborhood_nodes": 0},
                    {**args, "neighborhood_nodes": 121},
                    {**args, "neighborhood_nodes": None},
                    {**args, "anchor_node": None},
                    {**args, "anchor_node": row["id"]},
                    {**args, "anchor_node": "memory:" + "G" * 64},
                    {"query": "Cobalt", "anchor_node": anchor},
                    {**args, "workspace": "foreign"},
                    {**args, "include_activity": True},
                ):
                    before = read.call_count
                    self.assertEqual(call(bad, "/api/brain-map")[0], 400)
                    self.assertEqual(read.call_count, before)
            memory_anchor = next(
                n["id"] for n in larger["nodes"] if n.get("memory_id") == row["id"]
            )
            backend._call("forget", {"id": row["id"]})
            status, gone = call(
                {**args, "anchor_node": memory_anchor}, "/api/brain-map"
            )
            self.assertEqual(status, 200)
            self.assertEqual(gone["nodes"], [])
            self.assertEqual(gone["neighborhood"]["status"], "unavailable")
            self.assertNotIn(memory_anchor, json.dumps(gone))
            self.assertEqual(call({}, "/api/logout")[0], 200)
            self.assertEqual(call(args, "/api/brain-map")[0], 401)
