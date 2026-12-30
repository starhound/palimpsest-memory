"""Synthetic requested-predicate contrasts for opt-in Native fused support."""

import unittest
import tempfile
from pathlib import Path

from palimpsest.cognition import Native, _requested_slot_supported
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


# Each answer pair shares the entity/topic and a plausible numeric/place value;
# the negative states a nearby fact but not the predicate the question requests.
CONTRASTS = (
    (
        "When does the Riverbend art gallery close?",
        "The Riverbend art gallery closes at six.",
        "The Riverbend art gallery opens at noon.",
    ),
    (
        "When does the Cedar clinic open?",
        "The Cedar clinic opens at seven.",
        "The Cedar clinic closes at five.",
    ),
    (
        "Where does the Harbor library store returns?",
        "The Harbor library stores returns in the west alcove.",
        "The Harbor library accepts returns at the front desk.",
    ),
    (
        "How many rooms does the Willow inn have?",
        "The Willow inn has 18 rooms.",
        "The Willow inn has 18 windows.",
    ),
    (
        "Where does the Alder workshop make copper fittings?",
        "The Alder workshop makes copper fittings in Bay Two.",
        "The Alder workshop repairs copper fittings in Bay Two.",
    ),
    (
        "When does the Birch ferry operate?",
        "The Birch ferry operates at 6 am.",
        "The Birch ferry is inspected at 6 am.",
    ),
    (
        "When was the Maple theater renovated?",
        "The Maple theater was renovated in 2019.",
        "The Maple theater opened in 2019.",
    ),
    (
        "Where is the Granite depot located?",
        "The Granite depot is located beside the river.",
        "The Granite depot reopened beside the river.",
    ),
    (
        "When did the Summit bridge reopen?",
        "The Summit bridge reopened in April.",
        "The Summit bridge closed in April.",
    ),
    (
        "When is the Juniper archive open?",
        "The Juniper archive is open from 8 am to 5 pm.",
        "The Juniper archive stores shipping ledgers from 8 am to 5 pm.",
    ),
    (
        "Where does the Orchard garden grow?",
        "The Orchard garden grows beside the school.",
        "The Orchard garden is watered beside the school.",
    ),
    (
        "When does the Cypress agency inspect?",
        "The Cypress agency inspects the dam each spring.",
        "The Cypress agency repairs the dam each spring.",
    ),
)


class FusedSlotSupportTests(unittest.TestCase):
    def test_complex_location_paraphrase_defers_to_semantic_admission(self):
        self.assertIsNone(
            _requested_slot_supported(
                "Where did Mira put the lens made of brass at Lumen?",
                "At the Lumen observatory, Mira stored the brass lens in cabinet Rook.",
            )
        )

    def test_values_must_answer_the_requested_predicate(self):
        for question, fact in (
            (
                "When does the Riverbend art gallery close?",
                "Riverbend art gallery closes in the north wing.",
            ),
            (
                "When does the Riverbend art gallery close?",
                "Riverbend art gallery does not close at noon.",
            ),
            (
                "How many rooms does Willow inn have?",
                "Willow inn opened 2012 with rooms available.",
            ),
            (
                "Where is the Granite depot located?",
                "Granite depot was located in 2019.",
            ),
        ):
            with self.subTest(fact=fact):
                self.assertFalse(_requested_slot_supported(question, fact))

    def test_requested_slot_check_retains_supported_values_and_rejects_topic_echoes(
        self,
    ):
        retained = false_admissions = 0
        for query, positive, negative in CONTRASTS:
            with self.subTest(query=query, kind="positive"):
                retained += _requested_slot_supported(query, positive) is True
                self.assertTrue(_requested_slot_supported(query, positive))
            with self.subTest(query=query, kind="negative"):
                false_admissions += _requested_slot_supported(query, negative) is True
                self.assertFalse(_requested_slot_supported(query, negative))
        self.assertEqual((retained, false_admissions), (12, 0))
        self.assertFalse(
            _requested_slot_supported(
                "When does the Riverbend art gallery close?",
                "The Riverbend art gallery opens at noon. The theater closes at six.",
            )
        )

    @unittest.skipUnless(
        (Path(default_model_dir()) / "model.onnx").is_file(),
        "pinned offline semantic model is not installed",
    )
    def test_riverbend_opens_does_not_answer_when_gallery_closes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "slot-support.db", "synthetic", "desk")
            actor = CredentialRegistry(store).provision("synthetic", "test", "desk")
            source = Native(store, actor["token"])
            source._fused_dense_encoder = OnnxMiniLMEncoder(default_model_dir())
            source._fused_dense_encoder_key = (
                str(Path(default_model_dir()).resolve()),
                source._fused_dense_encoder.name,
            )
            wrong = remember_verified(
                store, "The Riverbend art gallery opens at noon.", "user"
            )["id"]
            right = remember_verified(
                store, "The Riverbend art gallery closes at six.", "user"
            )["id"]
            result = source.fused_candidates(
                "When does the Riverbend art gallery close?", abstain=True
            )
        self.assertEqual(result["status"], "supported")
        self.assertEqual([row["id"] for row in result["results"]], [right])
        self.assertNotIn(wrong, {row["id"] for row in result["results"]})


if __name__ == "__main__":
    unittest.main()
