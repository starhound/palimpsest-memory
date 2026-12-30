"""Synthetic opt-in fused semantic-support regressions using the pinned model."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.security import CredentialRegistry

from palimpsest.cognition import Native
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


# Discovery needs a skip receipt for each case, not one for setUpClass.
@unittest.skipUnless(
    (Path(default_model_dir()) / "model.onnx").is_file(),
    "pinned offline semantic model is not installed",
)
class FusedSemanticSupportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = OnnxMiniLMEncoder(Path(default_model_dir()))
        cls.encoder.encode(["offline pinned-model readiness probe"])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        store = Store(Path(self.temp.name) / "semantic.db", "demo", "desk")
        actor = CredentialRegistry(store).provision("synthetic", "test", "desk")
        self.source = Native(store, actor["token"])
        self.source._fused_dense_encoder = self.encoder
        self.source._fused_dense_encoder_key = (
            str(Path(default_model_dir()).resolve()),
            self.encoder.name,
        )
        self.store = store

    def remember(self, content):
        return remember_verified(self.store, content, "user")["id"]

    def test_selected_object_needs_a_unique_matching_container(self):
        question = "Which container held the model chosen for the regional fair?"
        empty = {"status": "abstained", "results": []}
        box = self.remember("The model was packed in a cedar crate.")
        self.assertEqual(self.source.fused_candidates(question, abstain=True), empty)
        self.remember("The team picked the bronze statue for the winter fair.")
        self.remember("The team did not select the metal model for the regional fair.")
        self.assertEqual(self.source.fused_candidates(question, abstain=True), empty)
        choice = self.remember(
            "The team selected the wooden model for the regional fair."
        )
        self.assertEqual(
            self.source.fused_candidates(question, abstain=True, limit=1), empty
        )
        result = self.source.fused_candidates(question, abstain=True)
        self.assertEqual([row["id"] for row in result["results"]], [choice, box])
        self.remember("The wooden model was stored in a silver case.")
        self.assertEqual(self.source.fused_candidates(question, abstain=True), empty)

    def test_selection_must_not_borrow_another_objects_container(self):
        query = "What container held the vase selected for the spring auction?"
        self.remember("Mia chose the porcelain vase for the spring auction.")
        self.remember("The glass vase was packed in a blue case.")
        self.remember("The porcelain vase was not stored in a white carton.")
        self.assertEqual(
            self.source.fused_candidates(query, abstain=True),
            {"status": "abstained", "results": []},
        )

    def test_storage_location_belongs_to_the_requested_object(self):
        query = "Where does the Willow Bay nursery keep seed packets?"
        for text in (
            "The nursery at Willow Bay keeps seed packets.",
            "The nursery at Willow Bay keeps pots in the shed and sells seed packets.",
            "The nursery at Willow Bay keeps seed envelopes near the fountain only if it rains.",
            "The nursery at Willow Bay keeps cash envelopes in the drawer.",
            "The nursery at Willow Bay keeps seed packets in winter.",
        ):
            self.remember(text)
        self.assertEqual(
            self.source.fused_candidates(query, abstain=True),
            {"status": "abstained", "results": []},
        )
        target = self.remember(
            "The nursery at Willow Bay keeps its seed envelopes in a metal box."
        )
        result = self.source.fused_candidates(query, abstain=True)
        self.assertEqual([r["id"] for r in result["results"]], [target])

    def test_storage_action_cannot_borrow_a_neighboring_location(self):
        query = "Where does the Elm library store maps?"
        self.remember("The Elm library stores maps and displays globes in the lobby.")
        self.remember(
            "The Elm library visitor says another library stores maps in a vault."
        )
        self.assertEqual(
            self.source.fused_candidates(query, abstain=True),
            {"status": "abstained", "results": []},
        )
        target = self.remember(
            "The Elm library keeps its maps inside the reading room."
        )
        result = self.source.fused_candidates(query, abstain=True)
        self.assertEqual([r["id"] for r in result["results"]], [target])

    def test_dated_actions_require_a_completed_event_and_its_own_subject(self):
        for query, fact, unrelated in (
            (
                "When did the station generator arrive?",
                "On 2025-02-06 the crew delivered the new generator to the station.",
                "On 2025-02-06 the crew delivered fuel to the station generator.",
            ),
            (
                "When was the upper reservoir pump checked?",
                "On 2025-03-04 the crew tested the pump at the upper reservoir.",
                "On 2025-03-04 the crew tested a valve near the upper reservoir pump.",
            ),
            (
                "Give the date when the orange trees were first planted.",
                "On 2025-04-05 the gardeners first planted the orange trees.",
                "On 2025-04-05 the gardeners planted the first basket of orange trees.",
            ),
        ):
            with self.subTest(query=query):
                self.remember(unrelated)
                self.remember(
                    fact.replace("the crew", "the crew never").replace(
                        "gardeners", "gardeners never"
                    )
                )
                self.assertEqual(
                    self.source.fused_candidates(query, abstain=True),
                    {"status": "abstained", "results": []},
                )
                target = self.remember(fact)
                result = self.source.fused_candidates(query, abstain=True)
                self.assertEqual([row["id"] for row in result["results"]], [target])

    def test_selection_requires_both_choice_and_unique_title(self):
        query = "What is the autumn film society selection called?"
        first = self.remember(
            "The film society chose the documentary as its autumn pick."
        )
        empty = {"status": "abstained", "results": []}
        self.assertEqual(self.source.fused_candidates(query, abstain=True), empty)
        second = self.remember("The documentary is titled Blue Lantern.")
        result = self.source.fused_candidates(query, abstain=True)
        self.assertEqual([r["id"] for r in result["results"]], [first, second])
        self.assertEqual(
            self.source.fused_candidates(query, abstain=True, limit=1), empty
        )
        self.remember("The documentary is titled Stone Orchard.")
        self.assertEqual(self.source.fused_candidates(query, abstain=True), empty)

    def test_subject_alone_does_not_establish_requested_action(self):
        query = "Which emblem appears on the garden gate?"
        self.remember("The garden gate opens onto a courtyard beside the fountain.")
        self.assertEqual(
            self.source.fused_candidates(query, abstain=True),
            {"status": "abstained", "results": []},
        )
        target = self.remember("A bronze owl emblem appears on the garden gate.")
        result = self.source.fused_candidates(query, abstain=True)
        self.assertEqual([row["id"] for row in result["results"]], [target])

    def test_passive_question_requires_more_than_a_shared_setting(self):
        query = "What meal was served aboard the evening train?"
        self.remember("The evening train carried a blue dining car.")
        self.assertEqual(
            self.source.fused_candidates(query, abstain=True),
            {"status": "abstained", "results": []},
        )
        target = self.remember("Fresh soup was served aboard the evening train.")
        result = self.source.fused_candidates(query, abstain=True)
        self.assertEqual([row["id"] for row in result["results"]], [target])

    def test_setting_overlap_does_not_supply_an_action_or_its_object(self):
        from palimpsest.cognition import _compatible, query_support_tokens

        for query, text in (
            (
                "Which animal name appears on the attic door?",
                "The attic door is painted red.",
            ),
            (
                "What dessert was served on the river cruise?",
                "The river cruise departed at noon.",
            ),
        ):
            with self.subTest(query=query):
                self.assertFalse(
                    _compatible(
                        query,
                        set(query_support_tokens(query)),
                        set(query_support_tokens(text)),
                        text,
                    )
                )

    def test_known_subject_does_not_supply_a_missing_fact(self):
        self.remember("The Northwind warehouse alarm was installed in May.")

        result = self.source.fused_candidates(
            "What is the Northwind warehouse alarm code?", abstain=True
        )

        self.assertEqual(result, {"status": "abstained", "results": []})

    def test_missing_role_date_and_explanation_are_not_topic_matches(self):
        self.remember(
            "The Lakeside clinic moved its vaccine freezer during the inspection."
        )
        for question in (
            "Who owns the Lakeside clinic vaccine freezer?",
            "What date was the Lakeside clinic inspection?",
            "Why was the Lakeside clinic vaccine freezer moved?",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    self.source.fused_candidates(question, abstain=True),
                    {"status": "abstained", "results": []},
                )

    def test_repair_timing_is_not_the_cause_of_failure(self):
        self.remember("The Lakeside clinic vaccine freezer was repaired after a storm.")
        result = self.source.fused_candidates(
            "Why did the Lakeside clinic vaccine freezer fail?", abstain=True
        )
        self.assertEqual(result, {"status": "abstained", "results": []})

    def test_independent_questions_retain_a_literal_witness(self):
        repair = self.remember(
            "The compressor was repaired by replacing a damaged seal."
        )
        delay = self.remember("The freight shipment delay was caused by a snowstorm.")
        result = self.source.fused_candidates(
            "What repaired the compressor, and what caused the freight shipment delay?",
            abstain=True,
        )
        self.assertEqual({row["id"] for row in result["results"]}, {repair, delay})

    def test_supported_cause_survives_unrelated_ownership_clause(self):
        cause = self.remember(
            "Copper deployment failed because an expired certificate blocked authentication."
        )
        ownership = self.remember("The billing dashboard is owned by the finance team.")

        result = self.source.fused_candidates(
            "Why did Copper deployment fail, and who owns the billing dashboard?",
            abstain=True,
        )

        self.assertEqual(result["status"], "supported")
        self.assertEqual({row["id"] for row in result["results"]}, {cause, ownership})

    def test_related_wrong_entity_is_not_a_cause_witness(self):
        right = self.remember(
            "Copper deployment failed because an expired certificate blocked authentication."
        )
        self.remember("Bronze deployment failed because a database was unavailable.")

        result = self.source.fused_candidates(
            "Why did Copper deployment fail?", abstain=True
        )

        self.assertEqual(result["status"], "supported")
        self.assertEqual([row["id"] for row in result["results"]], [right])

    def test_ticket_identifier_is_not_a_gate_code(self):
        self.remember("Ticket LB-914 for the Hearth library is assigned to Lou.")
        for question in (
            "What is the Hearth library gate code?",
            "Who designed the Hearth library gate?",
            "How much did the Hearth library gate cost?",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    self.source.fused_candidates(question, abstain=True)["status"],
                    "abstained",
                )

    def test_duration_is_bound_to_metric_and_phase(self):
        query = "How much battery life did the field radio have after the trial?"
        for content in (
            "Before the trial the field radio had 13 hours of battery life.",
            "After the trial the field radio battery life was unknown.",
            "After the trial the field radio was tested for 4 hours; battery life was unknown.",
            "After the trial the field radio retained 80 percent charge.",
            "After the trial the field radio lost 3 hours of battery life.",
        ):
            self.remember(content)
        self.assertEqual(
            self.source.fused_candidates(query, abstain=True),
            {"status": "abstained", "results": []},
        )
        expected = self.remember(
            "Following field test, portable radio retained 11 hours of battery life."
        )
        result = self.source.fused_candidates(query, abstain=True)
        self.assertEqual([row["id"] for row in result["results"]], [expected])

    def test_where_ranks_a_specific_location_before_a_topic_echo(self):
        self.remember(
            "Visitors leave wet boots at the lodge after a hike, then request directions from the staff."
        )
        target = self.remember(
            "Visitors bringing wet boots to the lodge must store them on the rack by the door."
        )
        result = self.source.fused_candidates(
            "Where should visitors leave wet boots at the lodge?", limit=1, abstain=True
        )
        self.assertEqual([row["id"] for row in result["results"]], [target])

    def test_missing_attributes_and_wrong_document_status_are_not_answers(self):
        self.remember(
            "An unsigned note discusses Fairview Wharf but gives no temperature."
        )
        self.remember(
            "The signed Fairview Wharf ledger lists a sample jar as the sole item."
        )
        self.remember(
            "The unsigned Fairview Wharf draft gives a temperature of 16 degrees."
        )
        self.remember("An unsigned note about Fairview Wharf provides no weight.")
        self.remember("The Fairview Wharf record gives no quantity or material.")
        for question in (
            "Does the signed Fairview Wharf record specify a temperature?",
            "How much does the Fairview Wharf record say the item weighs?",
            "What quantity does the Fairview Wharf record give?",
            "Which material is specified in the Fairview Wharf record?",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    self.source.fused_candidates(question, abstain=True),
                    {"status": "abstained", "results": []},
                )
        target = self.remember(
            "Signed Fairview Wharf record: temperature was 22 degrees."
        )
        result = self.source.fused_candidates(
            "Does the signed Fairview Wharf record specify a temperature?", abstain=True
        )
        self.assertEqual([r["id"] for r in result["results"]], [target])

    def test_record_maintenance_does_not_supply_the_missing_field(self):
        query = "What is the emergency contact for Dover Station?"
        self.remember("Dover Station emergency contact details were updated.")
        self.assertEqual(
            self.source.fused_candidates(query, abstain=True),
            {"status": "abstained", "results": []},
        )
        target = self.remember("The emergency contact for Dover Station is Maya.")
        result = self.source.fused_candidates(query, abstain=True)
        self.assertEqual([row["id"] for row in result["results"]], [target])

    def test_supported_paraphrase_remains_available(self):
        installation = self.remember(
            "The Northwind warehouse alarm was installed in May."
        )

        result = self.source.fused_candidates(
            "In which month was the Northwind warehouse alarm installed?", abstain=True
        )

        self.assertEqual(result["status"], "supported")
        self.assertEqual([row["id"] for row in result["results"]], [installation])

    def test_compound_multi_hop_keeps_both_supported_witnesses(self):
        failed = self.remember(
            "Copper deployment failed because of an expired certificate."
        )
        fixed = self.remember("Renewing the certificate fixed the Copper deployment.")
        near_match = self.remember("Copper deployment was scheduled for June.")

        result = self.source.fused_candidates(
            "Why did the Copper deployment fail and what fixed it?", abstain=True
        )

        self.assertEqual(result["status"], "supported")
        self.assertEqual({row["id"] for row in result["results"]}, {failed, fixed})
        self.assertNotIn(near_match, {row["id"] for row in result["results"]})


if __name__ == "__main__":
    unittest.main()
