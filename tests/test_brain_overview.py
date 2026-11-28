"""Overview is an authorized listing contract, never an empty semantic search."""
import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class BrainOverviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "overview.db", namespace="n", workspace="w")
        self.service = Service(self.store, require_principal=True)
        self.service.security.provision("reader", "fixture", "w", "read-write", token="overview-test")
        self.principal = self.service.security.authenticate("overview-test")
        self.cobalt = remember_verified(self.store, "Cobalt reviewed record", "fixture", entities=["Cobalt"])
        self.juniper = remember_verified(self.store, "Juniper disconnected record", "fixture", entities=["Juniper"])

    def overview(self, **kw):
        return self.service.dispatch("brain_map", {"query": "", "max_nodes": 120, "max_edges": 240, "max_bytes": 50000, **kw}, principal=self.principal)

    def test_empty_query_lists_disconnected_authorized_evidence(self):
        result = self.overview()
        self.assertEqual({n["memory_id"] for n in result["nodes"] if n["type"] == "memory"}, {self.cobalt["id"], self.juniper["id"]})
        self.assertEqual(result["overview"]["version"], "brain-overview-v1")
        self.assertEqual(result["overview"]["shown_memories"], 2)
        self.assertFalse(result["overview"]["has_more"])

    def test_overview_excludes_private_legacy_and_expired(self):
        hidden = remember_verified(self.store, "Private payload", "fixture", visibility="private", owner_agent="other", owner_deployment="other")
        legacy = self.store.remember("Unverified legacy payload", "fixture")
        expired = remember_verified(self.store, "Expired payload", "fixture")
        self.service.research.set_retention(expired["id"], "2000-01-01T00:00:00Z")
        out = self.overview()
        ids = {n.get("memory_id") for n in out["nodes"]}
        self.assertTrue({hidden["id"], legacy["id"], expired["id"]}.isdisjoint(ids))
        self.assertEqual(sum(n["type"] == "memory" for n in out["nodes"]), 2)

    def test_continuation_does_not_skip_groups_at_display_budget(self):
        for i in range(6):
            remember_verified(self.store, f"Extra evidence {i}", "fixture", entities=[f"Entity {i}"])
        ids = []
        position = 1
        for _ in range(20):
            out = self.overview(overview_page=position, max_nodes=3, max_edges=2)
            ids.extend(n["memory_id"] for n in out["nodes"] if n["type"] == "memory")
            if not out["overview"]["has_more"]:
                break
            self.assertGreater(out["overview"]["next_page"], position)
            position = out["overview"]["next_page"]
        self.assertEqual(len(ids), 8)
        self.assertEqual(len(set(ids)), 8)

    def test_nonempty_query_remains_query_bound(self):
        out = self.service.dispatch("brain_map", {"query": "Cobalt"}, principal=self.principal)
        self.assertEqual([n["memory_id"] for n in out["nodes"] if n["type"] == "memory"], [self.cobalt["id"]])
        self.assertNotIn("overview", out)
        with self.assertRaises(ValueError):
            self.service.dispatch("brain_map", {"query": "Cobalt", "overview_page": 2}, principal=self.principal)

    def test_forget_and_invalid_bound_and_foreign_scope(self):
        self.store.forget(self.cobalt["id"])
        self.assertNotIn(self.cobalt["id"], [n.get("memory_id") for n in self.overview()["nodes"]])
        for value in (True, 0, -1, 100001):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.overview(overview_page=value)
        with self.assertRaises(PermissionError):
            self.service.dispatch("brain_map", {"query": ""})
