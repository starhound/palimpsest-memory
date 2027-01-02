"""Native multi-hop delivery regressions using only disposable synthetic rows."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.security import CredentialRegistry

from palimpsest import cognition
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

QUERY = (
    "Which team stores the file required by the service managed by the Atlas program?"
)
CHAIN = (
    "Atlas program manages Service Orion.",
    "Service Orion requires data file Nimbus.",
    "Platform team stores data file Nimbus.",
)


@unittest.skipUnless(
    (Path(default_model_dir()) / "model.onnx").is_file(),
    "requires the pinned offline encoder",
)
class NativeChainDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = OnnxMiniLMEncoder(default_model_dir())

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "delivery.db"
        self.store = Store(self.path, "demo", "desk")
        reader = CredentialRegistry(self.store).provision("reader", "test", "desk")
        self.source = cognition.Native(self.store, reader["token"])
        self.source._fused_dense_encoder = self.encoder
        self.source._fused_dense_encoder_key = (
            str(Path(default_model_dir()).resolve()),
            self.encoder.name,
        )
        # A second Store instance is the independent writer for race controls.
        self.writer = Store(self.path, "demo", "desk")

    def remember(self, content, **kwargs):
        return remember_verified(self.store, content, "user", **kwargs)

    def remember_chain(self, contents=CHAIN):
        saved = [self.remember(text) for text in contents]
        ids = [row["id"] for row in saved]
        scope, exact_rows, _ = self.source.snapshot_times(ids)
        self.scope = scope
        by_id = {row["id"]: row for row in exact_rows}
        return [by_id[ident] for ident in ids]

    def lookup(self, limit=5, query=QUERY):
        return self.source.fused_candidates(query, abstain=True, limit=limit)

    def assert_exact_delivery(self, decision, rows):
        self.assertEqual(decision["status"], "supported")
        delivered = decision["results"]
        self.assertEqual(
            [(row["id"], row["revision"], row["content"]) for row in delivered],
            [(row["id"], row["revision"], row["content"]) for row in rows],
        )
        for candidate in delivered:
            self.assertTrue(candidate["candidate_sources"])
            self.assertIsInstance(candidate["lane_status"], dict)
            self.assertEqual(candidate["lane_status"]["dense"], "available")
            self.assertIsInstance(candidate["dense_similarity"], float)
            self.assertIn("lexical_match_score", candidate)

    def test_complete_chain_delivers_exact_revisions_and_small_limit_abstains(self):
        rows = self.remember_chain()

        decision = self.lookup()

        self.assert_exact_delivery(decision, rows)
        scope, exact_rows, _ = self.source.snapshot_times([row["id"] for row in rows])
        self.assertEqual(scope, self.scope)
        self.assertEqual(
            [(row["id"], row["revision"], row["content"]) for row in exact_rows],
            [(row["id"], row["revision"], row["content"]) for row in rows],
        )
        self.assertEqual(self.lookup(limit=2), {"status": "abstained", "results": []})

    def test_absent_and_private_start_both_withhold_chain(self):
        self.assert_missing_matches_private(0)

    def test_absent_and_private_middle_both_withhold_chain(self):
        self.assert_missing_matches_private(1)

    def test_absent_and_private_endpoint_both_withhold_chain(self):
        self.assert_missing_matches_private(2)

    def assert_missing_matches_private(self, index):
        rows = self.remember_chain()
        self.assert_exact_delivery(self.lookup(), rows)

        self.writer.forget(rows[index]["id"])
        missing = self.lookup()
        self.assertEqual(missing, {"status": "abstained", "results": []})

        private = self.remember(
            CHAIN[index],
            visibility="private",
            owner_agent="other-agent",
            owner_deployment="test",
        )
        unauthorized = self.lookup()

        # Compare the complete public envelope, not only returned identities.
        self.assertEqual(unauthorized, missing)
        self.assertNotIn(private["id"], json.dumps(unauthorized, sort_keys=True))
        self.assertNotIn(CHAIN[index], json.dumps(unauthorized, sort_keys=True))

    def test_private_duplicate_witness_cannot_change_any_delivered_field(self):
        rows = self.remember_chain()
        before = self.lookup()
        self.assert_exact_delivery(before, rows)

        hidden = self.remember(
            CHAIN[0],
            visibility="private",
            owner_agent="other-agent",
            owner_deployment="test",
        )
        after = self.lookup()

        self.assertEqual(after, before)
        self.assertNotIn(hidden["id"], json.dumps(after, sort_keys=True))

    def test_withdrawal_after_ranking_retries_without_partial_chain(self):
        rows = self.remember_chain()
        expected_ids = [row["id"] for row in rows]
        self.assert_exact_delivery(self.lookup(), rows)
        original_readback = self.source.snapshot_times
        observed = []

        def withdraw_selected_link(ids, *, partial=False):
            selected = list(ids)
            observed.append(selected)
            if len(observed) == 1:
                self.assertEqual(selected, expected_ids)
                # Withdrawal is committed through an independent Store instance
                # after ranking selected the complete three-witness chain.
                self.writer.forget(rows[1]["id"])
                scope, current, times = original_readback(selected, partial=partial)
                self.assertEqual(scope, self.scope)
                self.assertNotIn(rows[1]["id"], {item["id"] for item in current})
                return scope, current, times
            return original_readback(selected, partial=partial)

        with patch.object(
            self.source, "snapshot_times", side_effect=withdraw_selected_link
        ):
            decision = self.lookup()

        self.assertEqual(observed, [expected_ids])
        self.assertEqual(decision, {"status": "abstained", "results": []})

    def test_withdrawn_ranked_chain_can_retry_to_a_distinct_authorized_chain(self):
        original_rows = self.remember_chain()
        original_ids = [row["id"] for row in original_rows]
        self.assert_exact_delivery(self.lookup(), original_rows)
        fallback_contents = (
            "Atlas program manages Service Vega.",
            "Service Vega requires data file Cedar.",
            "Platform team stores data file Cedar.",
        )
        original_readback = self.source.snapshot_times
        observed = []
        fallback_rows = []

        def replace_after_ranking(ids, *, partial=False):
            selected = list(ids)
            observed.append(selected)
            if len(observed) == 1:
                self.assertEqual(selected, original_ids)
                for original in original_rows:
                    self.writer.forget(original["id"])
                fallback_saved = [
                    remember_verified(self.writer, text, "user")
                    for text in fallback_contents
                ]
                fallback_ids = [row["id"] for row in fallback_saved]
                _, exact_fallback, _ = original_readback(fallback_ids, partial=False)
                by_id = {row["id"]: row for row in exact_fallback}
                fallback_rows.extend(by_id[ident] for ident in fallback_ids)
            return original_readback(selected, partial=partial)

        with patch.object(
            self.source, "snapshot_times", side_effect=replace_after_ranking
        ):
            decision = self.lookup()

        self.assertEqual(observed, [original_ids, [row["id"] for row in fallback_rows]])
        self.assert_exact_delivery(decision, fallback_rows)
        self.assertTrue(
            set(original_ids).isdisjoint(row["id"] for row in decision["results"])
        )

    def test_incomplete_chain_is_abstained_but_dense_unavailability_is_not(self):
        self.remember_chain(CHAIN[:2])
        self.assertEqual(self.lookup(), {"status": "abstained", "results": []})

        from palimpsest.domains.cognition import cog_token

        with patch.object(
            cog_token,
            "default_model_dir",
            return_value=str(Path(self.temp.name) / "missing-model"),
        ):
            unavailable = self.source.fused_candidates(QUERY, abstain=True)

        self.assertEqual(unavailable, {"status": "unavailable"})


if __name__ == "__main__":
    unittest.main()
