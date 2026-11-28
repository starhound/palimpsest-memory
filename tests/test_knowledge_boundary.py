"""Canonical source admission without initializing or trusting claimed provenance."""

import tempfile
import unittest
from pathlib import Path

from contracts.operations import ContractError, ContractPermissionError, validate
from palimpsest.security import Principal
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class KnowledgeBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(
            Path(self.temp.name) / "memory.sqlite3", namespace="test", workspace="work"
        )
        self.service = Service(self.store)
        self.principal = Principal("p", "reader", "test", "work", "agent", "credential")

    def test_reading_empty_workspace_does_not_initialize_feature_schema(self):
        self.assertEqual(
            self.service.dispatch("source_list", {}, self.principal)["sources"], []
        )
        self.assertEqual(
            self.service.dispatch("source_graph", {}, self.principal)["nodes"], []
        )
        self.assertEqual(
            self.service.dispatch("knowledge_status", {}, self.principal)[
                "initialized"
            ],
            False,
        )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name GLOB 'knowledge_*'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM store_schema_checkpoints").fetchone()[
                    0
                ],
                2,
            )

    def test_source_operations_refuse_missing_identity_and_internal_sync(self):
        with self.assertRaises(ContractPermissionError):
            self.service.dispatch("source_list", {})
        for operation, args in [
            ("source_sync", {}),
            ("source_list", {"principal": self.principal}),
            ("source_upload", {"source_id": "x"}),
        ]:
            with self.assertRaises(ContractError):
                validate(operation, args)

    def test_dangling_source_marker_never_escapes_through_memory_surfaces(self):
        ordinary = remember_verified(
            self.store, "ordinarysafeterm document fact", "user"
        )
        claimed = remember_verified(
            self.store, "danglingsecretterm inaccessible fact", "user"
        )
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET provenance_ref='knowledge-proposal:missing' WHERE id=?",
                (claimed["id"],),
            )
        self.assertEqual(
            [row["id"] for row in self.store.search("ordinarysafeterm")],
            [ordinary["id"]],
        )
        self.assertEqual(self.store.search("danglingsecretterm"), [])
        self.assertEqual(self.store.search_hybrid("danglingsecretterm"), [])
        self.assertNotIn(claimed["id"], [row["id"] for row in self.store.list_facts()])
        with self.assertRaises(ValueError):
            self.store.inspect(claimed["id"])


if __name__ == "__main__":
    unittest.main()
