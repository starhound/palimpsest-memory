
import os
import tempfile
import unittest
from palimpsest.store import Store
from palimpsest.service import Service

class TestBSCProjectionLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_bsc.db")
        self.store = Store(self.db_path, namespace="test", workspace="dev")
        self.service = Service(self.store)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_bsc_put_and_query_association(self):
        res = self.store.bsc_put_association(
            subject="sky", relation="color", value="blue", role="primary"
        )
        self.assertIsNotNone(res.get("id"))
        self.assertEqual(res["subject"], "sky")
        self.assertEqual(res["relation"], "color")
        self.assertEqual(res["value"], "blue")
        self.assertEqual(res["role"], "primary")
        self.assertEqual(res["status"], "active")

        candidates = ["red", "blue", "green"]
        query_res = self.store.bsc_query_association(
            subject="sky", relation="color", candidates=candidates, role="primary"
        )
        self.assertTrue(len(query_res) > 0)
        self.assertEqual(query_res[0][0], "blue")
        self.assertGreater(query_res[0][1], 0.15)

    def test_bsc_put_and_query_sequence(self):
        items = ["start", "process", "finish"]
        res = self.store.bsc_put_sequence(items=items)
        self.assertIsNotNone(res.get("id"))
        self.assertEqual(res["kind"], "sequence")
        self.assertEqual(res["status"], "active")

        query_res = self.store.bsc_query_sequence(sequence=["start", "process", "finish"])
        self.assertTrue(len(query_res) > 0)
        self.assertGreater(query_res[0]["score"], 0.90)

    def test_bsc_transactional_invalidation_and_recovery(self):
        mem = self.store.remember("The sky is bright blue", source="user")
        assoc = self.store.bsc_put_association(
            subject="sky", relation="color", value="blue", memory_id=mem["id"]
        )
        proj_id = assoc["id"]

        inv_res = self.store.bsc_invalidate_projection(memory_id=mem["id"])
        self.assertEqual(inv_res["invalidated_count"], 1)

        with self.store._connection() as db:
            row = db.execute("SELECT status FROM bsc_projections WHERE id = ?", (proj_id,)).fetchone()
            self.assertEqual(row["status"], "invalidated")

        rec_res = self.store.bsc_recover_projections(projection_id=proj_id)
        self.assertEqual(rec_res["recovered_count"], 1)

        with self.store._connection() as db:
            row = db.execute("SELECT status FROM bsc_projections WHERE id = ?", (proj_id,)).fetchone()
            self.assertEqual(row["status"], "active")

    def test_bsc_purge_expired_and_rebuild(self):
        assoc = self.store.bsc_put_association(
            subject="temp", relation="state", value="transient", expires_at="2000-01-01T00:00:00Z"
        )

        purge_res = self.store.bsc_purge_expired()
        self.assertGreaterEqual(purge_res["purged_count"], 1)

        rebuild_res = self.store.bsc_rebuild_projections()
        self.assertIn("rebuilt_count", rebuild_res)

    def test_service_dispatch_bsc_operations(self):
        dispatch_res = self.service.dispatch(
            "bsc_put_association",
            {"subject": "ocean", "relation": "depth", "value": "deep"}
        )
        self.assertIsNotNone(dispatch_res.get("id"))

        query_res = self.service.dispatch(
            "bsc_query_association",
            {"subject": "ocean", "relation": "depth", "candidates": ["shallow", "deep"]}
        )
        self.assertTrue(len(query_res) > 0)
        self.assertEqual(query_res[0][0], "deep")


    def test_bsc_argument_metadata_registered(self):
        from contracts.operations import ARGUMENT_METADATA
        ops = [
            "bsc_put_association",
            "bsc_query_association",
            "bsc_put_sequence",
            "bsc_query_sequence",
            "bsc_invalidate_projection",
            "bsc_rebuild_projections",
            "bsc_purge_expired",
            "bsc_recover_projections",
        ]
        for op in ops:
            self.assertIn(op, ARGUMENT_METADATA, f"{op} missing from ARGUMENT_METADATA")
            for field, arg in ARGUMENT_METADATA[op].items():
                schema = arg.to_schema()
                self.assertIsNotNone(schema)

    def test_cli_bsc_projection_operations(self):
        from palimpsest.cli import build_parser
        parser = build_parser()
        subcommands = [
            "bsc-put-association",
            "bsc-query-association",
            "bsc-put-sequence",
            "bsc-query-sequence",
            "bsc-invalidate-projection",
            "bsc-rebuild-projections",
            "bsc-purge-expired",
            "bsc-recover-projections",
        ]
        for sub in subcommands:
            self.assertTrue(any(action.dest == "op" and sub in action.choices for action in parser._actions if hasattr(action, "choices")), f"{sub} missing from CLI subcommands")

if __name__ == "__main__":
    unittest.main()
