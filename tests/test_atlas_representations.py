"""Read-only, scope-bound BSC payloads for the interactive atlas."""

import hashlib
import tempfile
import unittest
from pathlib import Path

from adapters.local_ui_inventory import InvalidRequest, Inventory
from palimpsest import holographic
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class MemoryRepresentationsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "atlas.db", namespace="atlas", workspace="lab")
        self.service = Service(self.store, require_principal=True)
        self.service.security.provision("alice", "test", "lab", "read-write", token="atlas-alice")
        self.principal = self.service.security.authenticate("atlas-alice")

    def op(self, ids):
        return self.service.dispatch("memory_representations", {"fact_ids": ids}, principal=self.principal)

    def test_exact_native_encoding_and_read_only_contract(self):
        row = remember_verified(self.store, "Cobalt atlas records its exact source.", "fixture")
        with self.store.read_connection() as db:
            tables_before = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            counts_before = {name: db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                for name in tables_before if name not in {"sqlite_sequence"}}
        result = self.op([row["id"]])
        with self.store.read_connection() as db:
            tables_after = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            counts_after = {name: db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                for name in tables_after if name not in {"sqlite_sequence"}}
        item = result["items"][0]
        self.assertEqual(result["version"], "atlas-representations-v1")
        self.assertEqual(result["encoding"], "bsc-encode-text-v1")
        self.assertEqual(result["dimensions"], 8192)
        self.assertEqual(result["basis"], "derived_from_current_authorized_content")
        self.assertFalse(result["retrieval_used"])
        self.assertEqual(item["status"], "encoded")
        self.assertEqual(item["content_sha256"], hashlib.sha256(row["content"].encode()).hexdigest())
        self.assertEqual(item["vector_hex"], format(holographic.encode_text(row["content"]), "02048x"))
        self.assertNotIn(row["content"], repr(result))
        self.assertEqual(tables_after, tables_before)
        self.assertEqual(counts_after, counts_before)

    def test_limits_are_explicit_and_never_encode_prefixes(self):
        rows = [remember_verified(self.store, "x" * 4096, "fixture") for _ in range(9)]
        result = self.op([row["id"] for row in rows])
        self.assertEqual([item["status"] for item in result["items"]], ["encoded"] * 8 + ["batch_limit"])
        self.assertTrue(all(len(item["vector_hex"]) == 2048 for item in result["items"][:8]))
        self.assertNotIn("vector_hex", result["items"][-1])

        too_long = remember_verified(self.store, "y" * 4097, "fixture")
        limited = self.op([too_long["id"]])["items"][0]
        self.assertEqual(limited["status"], "source_limit")
        self.assertNotIn("vector_hex", limited)

        punctuation = remember_verified(self.store, "   !!!   ", "fixture")
        empty = self.op([punctuation["id"]])["items"][0]
        self.assertEqual(empty["status"], "empty")
        self.assertNotIn("vector_hex", empty)

    def test_legacy_content_is_derived_only_after_ordinary_scoped_inspection(self):
        row = self.store.remember("Legacy atlas note.", "fixture", visibility="private",
            owner_agent="alice", owner_deployment="test")
        inspected = self.service.dispatch("inspect", {"id": row["id"]}, principal=self.principal)
        self.assertEqual(inspected["status"], "active")
        self.assertNotEqual(inspected.get("provenance_status"), "verified")
        result = self.op([row["id"]])
        self.assertEqual(result["items"][0]["status"], "encoded")
        self.assertEqual(result["basis"], "derived_from_current_authorized_content")
        self.assertNotIn("eligible", result)

    def test_invalid_scope_and_currentness_fail_closed_without_partial_hashes(self):
        own = remember_verified(self.store, "Visible atlas source.", "fixture")
        foreign = remember_verified(self.store, "Foreign private source.", "fixture",
            owner_agent="bob", owner_deployment="test", visibility="private")
        expired = remember_verified(self.store, "Expired but still inspectable.", "fixture")
        with self.store.transaction() as db:
            db.execute("UPDATE memories SET t_invalid='2000-01-01T00:00:00Z' WHERE id=?", (expired["id"],))
        before = self.store.audit_list(limit=500)
        for ids in ([own["id"], foreign["id"]], ["missing-memory"]):
            with self.subTest(ids=len(ids)), self.assertRaisesRegex(ValueError, "memory representation unavailable"):
                self.op(list(ids))
        unavailable = self.op([expired["id"]])["items"][0]
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertNotIn("vector_hex", unavailable)
        self.assertEqual(self.store.audit_list(limit=500), before,
            "read-only denial must not append a content or identifier audit event")
        for ids in ([], [own["id"], own["id"]], ["x"] * 33):
            with self.subTest(count=len(ids)), self.assertRaises(ValueError):
                self.op(ids)


class _InventoryBackend:
    def __init__(self):
        self.rows = [{"id": "mem-1", "content": "A current atlas record.", "status": "active", "category": "general"}]
        self.after_representation = None

    def read(self, operation, args):
        if operation == "list_facts":
            return {"results": [dict(row) for row in self.rows], "total": len(self.rows)}
        if operation == "memory_representations":
            content = self.rows[0]["content"]
            item = {"memory_id": args["fact_ids"][0], "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                "status": "encoded", "vector_hex": "0" * 2048}
            if self.after_representation:
                self.after_representation()
            return {"version": "atlas-representations-v1", "encoding": "bsc-encode-text-v1", "dimensions": 8192,
                "basis": "derived_from_current_authorized_content", "retrieval_used": False, "items": [item]}
        raise AssertionError(operation)


class AtlasInventoryBindingTests(unittest.TestCase):
    def test_vectors_are_bound_to_fresh_inventory_and_source_hash(self):
        backend = _InventoryBackend()
        inventory = Inventory(backend)
        snapshot = inventory._load()[1]
        output = inventory.representations(snapshot, ["mem-1"])
        self.assertEqual(output["items"][0]["memory_id"], "mem-1")
        self.assertEqual(backend.rows[0]["content"], "A current atlas record.")

        backend.after_representation = lambda: backend.rows[0].update(content="Changed during encoding.")
        with self.assertRaises(ValueError):
            inventory.representations(snapshot, ["mem-1"])

    def test_stale_or_nonallowlisted_snapshot_is_refused_before_encoding(self):
        backend = _InventoryBackend()
        inventory = Inventory(backend)
        snapshot = inventory._load()[1]
        backend.rows[0]["content"] = "changed"
        with self.assertRaises(InvalidRequest):
            inventory.representations(snapshot, ["mem-1"])


if __name__ == "__main__":
    unittest.main()
