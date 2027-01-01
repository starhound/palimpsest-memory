"""End-to-end public contrasts for event cancellation and postponement."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.security import CredentialRegistry

from palimpsest.cognition import Native
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.fused_structured import structured_candidates
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class EventBindingTests(unittest.TestCase):
    def resolve(self, query, content):
        row = {"id": "event", "content": content, "candidate_sources": ["dense"]}
        return structured_candidates(query, [row], {"dense"})

    def test_reason_must_be_more_than_an_announcement_of_uncertainty(self):
        for text in (
            "The race was cancelled because the cause is unclear.",
            "The race was cancelled because the reason remains undetermined.",
            "The race was called off due to unverified reasons.",
            "The race was called off because the cause remains a mystery.",
        ):
            with self.subTest(evidence=text):
                self.assertEqual(self.resolve("Why was the race called off?", text), [])

    def test_crossings_are_not_transit_synonyms_for_all_modes(self):
        for requested, different in (
            ("train trip", "rail crossing"),
            ("rail crossing", "train trip"),
            ("bus journey", "coach voyage"),
            ("bicycle ride", "bike crossing"),
            ("ferry journey", "boat ride"),
        ):
            with self.subTest(requested=requested, different=different):
                self.assertEqual(
                    self.resolve(
                        f"Why was the {requested} called off?",
                        f"The {different} was cancelled because of flooding.",
                    ),
                    [],
                )

    def test_direct_causative_binds_event_and_status_with_no_fallback(self):
        for change in ("postponed", "called off"):
            question = f"Why was the concert {change}?"
            text = f"The storm caused the concert to be {change}."
            with self.subTest(change=change):
                self.assertEqual(
                    [x["content"] for x in self.resolve(question, text)], [text]
                )
                self.assertEqual(
                    self.resolve(question, text.replace("concert", "concert tour")), []
                )
                self.assertEqual(
                    self.resolve(question, text.replace("caused", "never caused")), []
                )
                self.assertEqual(
                    self.resolve(question, text.replace("caused", "nearly caused")), []
                )
                self.assertEqual(
                    self.resolve(question, text.replace("caused", "might have caused")),
                    [],
                )


@unittest.skipUnless(
    (Path(default_model_dir()) / "model.onnx").is_file(), "requires pinned encoder"
)
class EventCauseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = OnnxMiniLMEncoder(default_model_dir())

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(Path(root.name) / "events.db", "demo", "desk")
        token = CredentialRegistry(self.store).provision("reader", "test", "desk")[
            "token"
        ]
        self.source = Native(self.store, token)
        self.source._fused_dense_encoder = self.encoder
        self.source._fused_dense_encoder_key = (
            str(Path(default_model_dir()).resolve()),
            self.encoder.name,
        )

    def add(self, text):
        return remember_verified(self.store, text, "user")["id"]

    def assert_cause(self, query, *ids):
        hit = self.source.fused_candidates(query, abstain=True)
        self.assertEqual(hit["status"], "supported" if ids else "abstained")
        self.assertEqual([r["id"] for r in hit["results"]], list(ids))

    def test_same_subject_action_and_reason_must_coincide(self):
        for text in (
            "The reading was delayed because of a power outage.",
            "The reading was not called off because of snow.",
            "The library reading was called off because of snow.",
            "The reading was canceled. The concert was canceled due to illness.",
            "The reading was cancelled because of an unknown cause.",
            "Was the reading called off due to a leak?",
            "The reading was cancelled due to a leak if the building flooded.",
            "The concert was called off owing to illness.",
        ):
            self.add(text)
        query = "Why was the reading called off?"
        self.assert_cause(query)
        good = self.add("The reading was canceled because the author was ill.")
        self.assert_cause(query, good)
        self.assert_cause("Why was the reading cancelled?", good)

    def test_distinguish_postponement_and_project_qualifiers(self):
        for text in (
            "The Oak West launch was postponed because of smoke.",
            "The Oak launch was cancelled because the grant expired.",
            "The Oak launch was put off. The raffle was postponed because of rain.",
        ):
            self.add(text)
        query = "Why was the Oak launch put off?"
        self.assert_cause(query)
        good = self.add("The Oak launch was postponed owing to a storm.")
        self.assert_cause(query, good)
        self.assert_cause("Why was the Oak launch postponed?", good)
        self.assert_cause("Why was the Oak East launch postponed?")

    def test_transport_modes_are_not_interchangeable(self):
        rail = self.add("The rail trip was canceled because of flooding.")
        road = self.add("The bus journey was cancelled due to roadworks.")
        self.add("The air journey was postponed due to ice.")
        self.add("The ferry booking was cancelled because of a card error.")
        self.add("The ferry trip was delayed due to ice.")
        self.assert_cause("Why was the train journey called off?", rail)
        self.assert_cause("Why was the coach trip called off?", road)
        self.assert_cause("Why was the boat crossing called off?")
        water = self.add("The ferry trip was canceled because of gale warnings.")
        self.assert_cause("Why was the boat crossing called off?", water)
        self.assert_cause("Why was the evening boat crossing called off?")
        self.assert_cause("Why was the coach trip called off?", road)
        self.assert_cause("Why was the train journey called off?", rail)
        self.store.forget(water)
        self.assert_cause("Why was the boat crossing called off?")

    def test_empty_circular_reported_and_speculative_causes_are_not_answers(self):
        query = "Why was the race called off?"
        for text in (
            "The race was canceled because of.",
            "The race was cancelled due to reasons.",
            "The race was cancelled due to TBD.",
            "The race was cancelled because the organizers say so.",
            "Staff think a storm forced the cancellation of the race.",
            "The race was cancelled because it was cancelled.",
            "The race was cancelled due to an unspecified issue.",
            "A leak might have caused the cancellation of the race.",
        ):
            self.add(text)
        self.assert_cause(query)
        good = self.add(
            "The race was cancelled because the organizers decided not to participate."
        )
        self.assert_cause(query, good)

    def test_do_not_pick_a_journey_when_multiple_aliases_or_reasons_compete(self):
        query = "Why was the train trip called off?"
        self.add("The rail journey was canceled because of a landslide.")
        self.add("The rail trip was canceled because the crew went on strike.")
        self.assert_cause(query)
        exact = self.add("The train trip was called off due to a fallen tree.")
        self.assert_cause(query, exact)
        self.add("The train trip was canceled due to signal trouble.")
        self.assert_cause(query)

    def test_no_cause_or_wrong_event_then_a_direct_affirmative(self):
        self.add("The race was cancelled because the cause is unclear.")
        self.add("The rail crossing was cancelled because of flooding.")
        self.add("The storm caused the concert to be postponed.")
        self.assert_cause("Why was the race called off?")
        self.assert_cause("Why was the train trip called off?")
        self.assert_cause("Why was the concert called off?")
        good = self.add("The storm caused the concert to be called off.")
        self.assert_cause("Why was the concert called off?", good)
        self.store.forget(good)
        self.assert_cause("Why was the concert called off?")

    def test_active_cause_and_split_event_report(self):
        self.add("The concert was cancelled. The museum closed because of flooding.")
        self.assert_cause("Why was the concert cancelled?")
        good = self.add("A power outage forced the cancellation of the concert.")
        self.assert_cause("Why was the concert cancelled?", good)


if __name__ == "__main__":
    unittest.main()
