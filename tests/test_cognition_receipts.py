import tempfile
import unittest
from pathlib import Path

from palimpsest.security import CredentialRegistry

from palimpsest.cognition import Native
from palimpsest.domains.cognition.orchestration import coordinate
from palimpsest.domains.cognition.receipts import selection_receipt
from palimpsest.store import Store


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "store.db", "synthetic", "receipt")
        self.ids = {}
        for key, content in {
            "incident": "Synthetic launch failed during deployment.",
            "correction": "Synthetic rollback corrected the deployment failure.",
            "success": "Synthetic deployment succeeded after rollback.",
        }.items():
            row = self.store.remember(content, "fixture")
            self.store.provenance_repair(row["id"], source_ref="synthetic-receipt-test")
            self.ids[key] = row["id"]
        self.registry = CredentialRegistry(self.store)
        self.actor = self.registry.provision("receipt-reader", "test", "receipt")
        self.source = Native(self.store, self.actor["token"])

    def _producer(self):
        selected = self.source.select("launch failed", {"max_ids": 3, "max_bytes": 65536})
        self.assertEqual([row["id"] for row in selected["refs"]], [self.ids["incident"]])
        revision = selected["refs"][0]["revision"]
        incident, correction, success = (self.ids[key] for key in ("incident", "correction", "success"))
        graph = {
            incident: {"id": incident, "scope": "synthetic", "revision": revision,
                       "citation": "synthetic://incident/1", "children": [correction]},
            correction: {"id": correction, "scope": "synthetic", "revision": "placeholder",
                         "citation": "synthetic://correction/1", "children": [success]},
            success: {"id": success, "scope": "synthetic", "revision": "placeholder",
                      "citation": "synthetic://success/1", "children": []},
        }
        _, rows = self.source.snapshot([correction, success])
        revisions = {row["id"]: row["revision"] for row in rows}
        graph[correction]["revision"] = revisions[correction]
        graph[success]["revision"] = revisions[success]
        revisions[incident] = revision
        outcome = coordinate(
            self.source, [{"name": "history", "query": "launch failed"}],
            graph=graph, scope="synthetic", revisions=revisions,
            recheck=lambda row: self.source.snapshot([row["id"]])[1][0]["revision"],
            budget=3, opted_in=True,
        )
        return selected, outcome

    def test_real_native_producer_receipt_revalidates_transitive_citations(self):
        selected, outcome = self._producer()
        self.assertEqual(outcome["status"], "complete")
        from palimpsest.domains.cognition.orchestration import producer_selections
        self.assertIn(selected, producer_selections(outcome))
        from palimpsest import cognition_lifecycle as lifecycle
        state = lifecycle.State(lifecycle.open_private_db(Path(self.temp.name) / "working-set-state.db"))
        self.addCleanup(state.close)
        engine = lifecycle.Engine(self.source, lifecycle.SQLiteWorkingSets(state), state)
        bound = engine.bind("receipt-set", [self.ids["incident"]], confirm=True,
                            request_id="receipt-bind")
        refresh = engine.refresh("receipt-set", [self.ids["incident"]],
                                 expected_generation=bound["generation"], confirm=True,
                                 request_id="receipt-refresh")
        self.assertEqual((refresh["status"], refresh["generation"]), ("bound", 2))
        with self.store.read_session(), self.store.read_connection() as db:
            before = {row[0]: db.execute(f'SELECT COUNT(*) FROM "{row[0]}"').fetchone()[0]
                      for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                      if not row[0].startswith("sqlite_")}
        result = selection_receipt(
            self.source, selected, outcome, budget={"candidates": 3, "bytes": 1000},
            refresh=refresh,
        )
        self.assertEqual(result["routes"], {"history": "complete"})
        self.assertEqual([row["id"] for row in result["evidence"]],
                         [self.ids["incident"], self.ids["correction"], self.ids["success"]])
        self.assertEqual(result["budget"], {
            "candidates": 3, "bytes": 65536, "depth": 4, "fanout": 8,
            "timeout_ms": 250, "candidates_used": 1, "bytes_used": outcome["budget"]["bytes_used"],
        })
        self.assertEqual(result["refresh"]["status"], "bound")
        self.assertEqual(result["consolidation"], None)
        with self.store.read_session(), self.store.read_connection() as db:
            after = {row[0]: db.execute(f'SELECT COUNT(*) FROM "{row[0]}"').fetchone()[0]
                     for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                     if not row[0].startswith("sqlite_")}
        self.assertEqual(after, before)

    def test_unrelated_or_stale_transitive_evidence_withdraws_all_metadata(self):
        selected, outcome = self._producer()
        unrelated = self.store.remember("Synthetic unrelated record.", "fixture")
        self.store.provenance_repair(unrelated["id"], source_ref="synthetic-receipt-test")
        _, current = self.source.snapshot([unrelated["id"]])
        bad = dict(outcome)
        bad["evidence"] = [{"id": unrelated["id"], "revision": current[0]["revision"],
                            "route": "temporal"}]
        self.assertEqual(selection_receipt(self.source, selected, bad)["status"], "unavailable")
        outcome["evidence"] = [{"id": unrelated["id"], "revision": current[0]["revision"],
                               "route": "temporal"}]
        self.assertEqual(selection_receipt(self.source, selected, outcome)["status"], "unavailable")
        selected, outcome = self._producer()
        bad = dict(outcome)
        bad["evidence"] = [*outcome["evidence"], {
            "id": unrelated["id"], "revision": "wrong-revision", "route": "temporal"}]
        result = selection_receipt(self.source, selected, bad,
                                   budget={"candidates": 0}, refresh={"status": "refreshed"})
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["evidence"])
        self.assertIsNone(result["budget"])
        self.assertIsNone(result["refresh"])

    def test_caller_injected_ancillary_ref_cannot_probe_unrelated_record(self):
        selected, outcome = self._producer()
        unrelated = self.store.remember("Synthetic unrelated secret marker.", "fixture")
        self.store.provenance_repair(unrelated["id"], source_ref="synthetic-receipt-test")
        _, rows = self.source.snapshot([unrelated["id"]])
        result = selection_receipt(
            self.source, selected, outcome,
            refresh={"status": "refreshed", "refs": [{
                "id": unrelated["id"], "revision": rows[0]["revision"],
            }]},
        )
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["refresh"])
        self.assertIsNone(result["evidence"])

    def test_revocation_or_denial_withdraws_receipt_and_read_is_side_effect_free(self):
        selected, outcome = self._producer()
        def row_counts():
            with self.store.read_session(), self.store.read_connection() as db:
                return db.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        admin = self.registry.provision("receipt-admin", "test", "receipt", "admin")
        admin_actor = self.registry.authenticate(admin["token"])
        self.registry.revoke(self.actor["credential_id"], actor=admin_actor)
        before = row_counts()
        result = selection_receipt(self.source, selected, outcome,
                                   budget={"candidates": 0}, refresh={"status": "refreshed"})
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(row_counts(), before)

    def test_denied_inspection_does_not_read_source(self):
        class Denied:
            def snapshot(self, *args, **kwargs):
                raise AssertionError("must not read")
        result = selection_receipt(Denied(), {}, {}, authorized=False)
        self.assertEqual(result["status"], "unavailable")

    def test_malformed_and_arbitrary_status_inputs_withhold_receipt(self):
        selected, outcome = self._producer()
        bad = dict(outcome)
        bad["coverage"] = {"temporal": "private arbitrary text"}
        self.assertEqual(selection_receipt(self.source, selected, bad)["status"], "unavailable")
        self.assertEqual(selection_receipt(
            self.source, selected, outcome, refresh={"status": "synthetic private text"}
        )["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
