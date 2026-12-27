"""0.21 disposable regressions for scope isolation and hybrid search."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters import palimpsest_mcp
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class ReleaseScopeIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic.sqlite3"
        with patch.dict(os.environ, {"PALIMPSEST_EMBEDDING_ENABLED": "0", "LANGFUSE_ENABLED": "0"}):
            self.store = Store(self.path, namespace="release", workspace="alpha")
            self.service = Service(self.store)
            self.owner = Identity("reviewer", "disposable-deployment", "alpha")

    def test_cross_scope_conflict_is_invisible_to_hybrid_search(self):
        # Similar conflicting claims live in another workspace in the same disposable DB.
        local = remember_verified(
            self.store, "Copper archive retention is 30 days", "fixture:policy",
            t_valid="2026-01-01T00:00:00Z",
        )
        foreign_store = Store(self.path, namespace="release", workspace="beta")
        foreign = remember_verified(
            foreign_store, "Copper archive retention is 60 days", "fixture:policy",
            t_valid="2026-01-02T00:00:00Z",
        )
        with foreign_store._connection(write=True) as db:
            db.execute("UPDATE memories SET conflict_status='unresolved' WHERE id=?", (foreign["id"],))

        # Exercise the named public adapter entrypoint, with the normal Service dispatcher.
        with patch.object(palimpsest_mcp, "get_service", return_value=self.service):
            result = palimpsest_mcp.memory_search_hybrid("Copper archive retention", limit=5)
        self.assertEqual([row["id"] for row in result["results"]], [local["id"]])
        self.assertEqual(result["retrieval_status"], "supported")
        # Foreign conflict state neither suppresses nor leaks into the local result.
        self.assertIsNone(self.store.inspect(local["id"])["conflict_status"])
        self.assertEqual(foreign_store.inspect(foreign["id"])["workspace"], "beta")

    def test_cross_scope_consolidation_refuses_before_creating_gist(self):
        local = self.store.remember("Copper shelf inventory note", "user")
        foreign_store = Store(self.path, namespace="release", workspace="beta")
        foreign = foreign_store.remember("Copper shelf supplier note", "user")
        # Same-namespace identifiers are not sufficient authority to combine workspaces.
        with self.assertRaises((PermissionError, ValueError)):
            self.service.dispatch(
                "consolidate", {"fact_ids": [local["id"], foreign["id"]]}, principal=self.owner
            )
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM gists").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM memories WHERE id=?", (local["id"],)).fetchone()[0], "active")
        self.assertEqual(foreign_store.inspect(foreign["id"])["status"], "active")


if __name__ == "__main__":
    unittest.main()
