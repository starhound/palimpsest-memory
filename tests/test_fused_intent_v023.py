"""Guard the opt-in Native evidence boundary using fresh, public synthetic examples."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.security import CredentialRegistry

from palimpsest import cognition
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class HolderTests(unittest.TestCase):
    def test_holder_possessive_is_not_part_of_the_object(self):
        question = "Where does Glass Cove store its kayaks?"
        self.assertTrue(
            cognition._storage_location(
                question, "Glass Cove keeps kayaks in the boathouse."
            )
        )
        self.assertTrue(
            cognition._storage_location(
                question, "Glass Cove keeps its kayaks in the boathouse."
            )
        )
        self.assertTrue(
            cognition._storage_location(
                "Where did Atlas Guides keep their maps?",
                "Atlas Guides stored the maps near the entrance.",
            )
        )
        for bad in (
            "North Glass Cove keeps kayaks in a tent.",
            "Glass Cove stores their canoes in a shed.",
            "Glass Cove stores kayaks and rents bikes in the yard.",
            "Glass Cove stores kayaks in winter.",
            "Glass Cove stored kayaks in a barn.",
            "Glass Cove never keeps kayaks in its boathouse.",
            "Glass Cove stores kayaks in the shed if it rains.",
            "Glass Cove keeps its kayaks in the winter.",
            "Glass Cove keeps its kayaks in its winter.",
            "Glass Cove stores its kayaks in its.",
            "Glass Cove stores its kayaks in a location yet to be decided.",
            "Glass Cove keeps kayaks at an undisclosed location.",
            "Glass Cove stores its kayaks in good condition.",
            "Glass Cove stores its kayaks in a shed?",
            "Glass Cove keeps kayaks in a shed unless it rains.",
        ):
            with self.subTest(bad=bad):
                self.assertFalse(cognition._storage_location(question, bad))


@unittest.skipUnless(
    (Path(default_model_dir()) / "model.onnx").is_file(),
    "requires the pinned offline encoder",
)
class IntentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = OnnxMiniLMEncoder(default_model_dir())

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.store = Store(Path(home.name) / "intent.db", "demo", "desk")
        self.reader = CredentialRegistry(self.store).provision("reader", "test", "desk")
        self.source = cognition.Native(self.store, self.reader["token"])
        self.source._fused_dense_encoder = self.encoder
        self.source._fused_dense_encoder_key = (
            str(Path(default_model_dir()).resolve()),
            self.encoder.name,
        )

    def remember(self, text):
        return remember_verified(self.store, text, "user")["id"]

    def lookup(self, question, limit=5):
        return self.source.fused_candidates(question, abstain=True, limit=limit)

    def test_location_revalidated_at_delivery(self):
        question = "Where does Glass Cove store its kayaks?"
        self.remember("North Glass Cove stores kayaks in a trailer.")
        self.remember("Glass Cove stores kayaks in winter.")
        absent = self.lookup(question)
        self.assertEqual(absent, {"status": "abstained", "results": []})
        target = self.remember("Glass Cove keeps kayaks in its boathouse.")
        hit = self.lookup(question)
        self.assertEqual([r["id"] for r in hit["results"]], [target])
        original = self.source.snapshot_times

        def withdraw(ids, *, partial=False):
            self.assertEqual(ids, [target])
            self.store.forget(target)
            return original(ids, partial=partial)

        with patch.object(
            self.source, "snapshot_times", side_effect=withdraw
        ) as readback:
            self.assertEqual(self.lookup(question), absent)
            readback.assert_called_once()
        self.assertEqual(self.lookup(question), absent)

    def test_causal_role_does_not_transfer_between_objects(self):
        question = "What caused the medication delivery to go bad?"
        for text in (
            "A broken cooler spoiled the fruit shipment.",
            "The medication delivery spoiled the sample.",
            "The medicine shipment was late because of a storm.",
            "A broken cooler never spoiled the medicine shipment.",
            "A broken cooler spoiled the medicine shipment if left running.",
            "A faulty cooler spoiled the medication delivery log.",
            "A faulty cooler may have spoiled the medicine shipment.",
            "The medicine shipment spoiled. A truck was delayed due to ice.",
        ):
            self.remember(text)
        self.assertEqual(self.lookup(question), {"status": "abstained", "results": []})
        witness = self.remember("A damaged cooler spoiled the medicine shipment.")
        self.assertEqual([r["id"] for r in self.lookup(question)["results"]], [witness])
        self.store.forget(witness)
        self.assertEqual(self.lookup(question), {"status": "abstained", "results": []})

    def test_affirmative_causal_assertion_survives_unrelated_qualifiers(self):
        question = "What caused the cooling pipe to freeze?"
        for text in (
            "The cooling pipe froze because of that power cut.",
            "Power and heat caused the cooling pipe to freeze.",
            "A power cut froze the cooling pipe. It was not caused by a valve failure.",
        ):
            with self.subTest(text=text):
                witness = self.remember(text)
                try:
                    result = self.lookup(question, limit=1)
                    self.assertEqual(result["status"], "supported")
                    self.assertEqual([row["id"] for row in result["results"]], [witness])
                    self.assertEqual(len(result["results"]), 1)
                    _, snapshot = self.source.snapshot([witness])
                    self.assertEqual(result["results"][0]["revision"], snapshot[0]["revision"])
                finally:
                    self.store.forget(witness)

    def test_causal_semantic_comparison_checks_the_existing_deadline_around_encoding(self):
        events = []

        class RecordingEncoder:
            def encode(inner, texts):
                events.append("encode")
                return IntentTests.encoder.encode(texts)

        result = cognition._state_change_rejections(
            "What caused the white bowl to break?",
            [{"id": "candidate", "content": "The impact broke the black dish."}],
            RecordingEncoder(),
            lambda: events.append("check_time"),
        )
        self.assertEqual(events, ["check_time", "encode", "check_time"])
        self.assertEqual(result, {"candidate"})

    def test_state_change_does_not_join_uncertain_or_separate_clauses(self):
        question = "What caused the cooling pipe to freeze?"
        for text in (
            "The cooling pipe might have frozen because of a power cut.",
            "A power cut reportedly froze the cooling pipe.",
            "A power cut never froze the cooling pipe.",
            "A worker said a power cut froze the cooling pipe.",
            "A power cut shut down a turbine. The cooling pipe froze.",
        ):
            with self.subTest(text=text):
                witness = self.remember(text)
                try:
                    self.assertEqual(self.lookup(question), {"status": "abstained", "results": []})
                finally:
                    self.store.forget(witness)

    def test_state_change_accepts_an_explicit_cause_without_borrowing_a_detail(self):
        question = "What caused the cooling pipe to freeze?"
        for text in (
            "The cooling pipe froze because of unknown causes.",
            "The cooling pipe broke because of a pressure spike.",
            "The cooling pipe froze. The door jammed due to ice.",
            "Did the bitter cold freeze the cooling pipe?",
            "A worker claimed a storm froze the cooling pipe.",
            "The heating pipe froze because of a storm.",
        ):
            self.remember(text)
        self.assertEqual(self.lookup(question), {"status": "abstained", "results": []})
        witness = self.remember("The cooling pipe froze because of a power cut.")
        self.assertEqual([r["id"] for r in self.lookup(question)["results"]], [witness])

    def test_similarity_does_not_override_a_contrasting_qualifier_or_a_report(self):
        for text in (
            "The impact broke the black bowl.",
            "The crew doubts the pressure broke the white bowl.",
            "A worker speculated that a fall broke the white bowl.",
            "The damage report says heat broke the white bowl.",
            "The gardener wondered whether frost broke the white bowl.",
            "A scratch on the white bowl was found after the fall.",
        ):
            self.remember(text)
        query = "What caused the white bowl to break?"
        self.assertEqual(self.lookup(query), {"status": "abstained", "results": []})
        good = self.remember("The impact broke the white bowl.")
        self.assertEqual([r["id"] for r in self.lookup(query)["results"]], [good])

    def test_change_of_state_requires_positive_evidence_with_the_right_identity(self):
        question = "What caused the Oak pump to break?"
        self.remember("A power surge broke the Oak Ridge pump.")
        self.remember("A power surge broke the Elm pump.")
        self.remember("The Oak pump broke the circuit breaker.")
        self.remember("The Oak pump never broke due to heat.")
        self.assertEqual(self.lookup(question), {"status": "abstained", "results": []})
        witness = self.remember("A blocked intake broke the Oak pump.")
        self.assertEqual([r["id"] for r in self.lookup(question)["results"]], [witness])
        self.assertEqual(
            self.lookup("What caused the Oak valve to break?"),
            {"status": "abstained", "results": []},
        )
