import unittest

from palimpsest.fused_structured import join_two_record_evidence


def row(ident, content, *, eligible=True, sources=("lexical",)):
    return {
        "id": ident,
        "revision": 1,
        "content": content,
        "candidate_sources": list(sources),
        "lane_status": {"lexical": "available"},
        "eligible": eligible,
    }


class TwoRecordEvidenceTests(unittest.TestCase):
    def test_joins_affirmative_shared_bridge_for_implicit_question(self):
        query = "Which team handles the equipment required by the Pine Creek survey?"
        fused = [
            row("survey", "Pine Creek survey requires a blue laser rangefinder."),
            row("crew", "Trail crew stores and checks out the blue laser rangefinder."),
        ]
        joined = join_two_record_evidence(query, fused)
        self.assertEqual([r["id"] for r in joined], ["survey", "crew"])

    def test_rejects_unrelated_distractor_even_when_query_terms_are_split(self):
        query = "Which team handles the equipment required by the Pine Creek survey?"
        fused = [
            row("survey", "Pine Creek survey requires a blue laser rangefinder."),
            row("distractor", "Trail crew stores a red first aid kit."),
        ]
        self.assertEqual(join_two_record_evidence(query, fused), [])

    def test_rejects_shared_bridge_for_wrong_subject(self):
        query = "Which team handles equipment required by the Pine Creek survey?"
        fused = [
            row("wrong-survey", "Lakeview survey requires a blue laser rangefinder."),
            row("crew", "Trail crew stores and checks out the blue laser rangefinder."),
        ]
        self.assertEqual(join_two_record_evidence(query, fused), [])

    def test_bridge_must_answer_the_requested_relation_and_match_identity(self):
        source = row("src", "Pine Creek survey requires a blue laser rangefinder.")
        crew = row("crew", "Trail crew stores the blue laser rangefinder.")
        for question in (
            "Which team handles equipment required by the Pine Lake survey?",
            "What is the cost of the equipment that the Pine Creek survey needs?",
            "Which vendor supplies the equipment that the Pine Creek survey needs?",
            "Which team handles equipment required by the Pine Creek survey in winter?",
        ):
            with self.subTest(question=question):
                self.assertEqual(join_two_record_evidence(question, [source, crew]), [])
        self.assertEqual(
            join_two_record_evidence(
                "Who should be contacted for access to the room used for the pottery kiln?",
                [
                    row("a", "The pottery kiln is installed in Studio A."),
                    row("b", "Jean manages Studio B access."),
                ],
            ),
            [],
        )

    def test_partial_object_overlap_is_not_a_bridge(self):
        query = "Which team handles equipment required by the Pine Creek survey?"
        for wrong in ("red laser rangefinder", "blue laser pointer"):
            pair = [
                row("a", "Pine Creek survey requires a blue laser rangefinder."),
                row("b", f"Trail crew stores a {wrong}."),
            ]
            self.assertEqual(join_two_record_evidence(query, pair), [])

    def test_rejects_ineligible_record(self):
        query = "Which team handles equipment required by the Pine Creek survey?"
        fused = [
            row("survey", "Pine Creek survey requires a blue laser rangefinder."),
            row(
                "private",
                "Trail crew stores and checks out the blue laser rangefinder.",
                eligible=False,
            ),
        ]
        self.assertEqual(join_two_record_evidence(query, fused), [])

    def test_rejects_ambiguous_bridge(self):
        query = "Which team handles equipment required by the Pine Creek survey?"
        fused = [
            row(
                "survey",
                "Pine Creek survey requires a blue laser rangefinder and a spare compass.",
            ),
            row("crew", "Trail crew stores and checks out the blue laser rangefinder."),
            row("maps", "Map team stores and checks out the spare compass."),
        ]
        self.assertEqual(join_two_record_evidence(query, fused), [])

    def test_rejects_shared_topic_without_affirmative_relation_on_both_hops(self):
        query = "Which team handles equipment required by the Pine Creek survey?"
        fused = [
            row("survey", "Pine Creek survey mentions a blue laser rangefinder."),
            row("crew", "Trail crew stores and checks out the blue laser rangefinder."),
        ]
        self.assertEqual(join_two_record_evidence(query, fused), [])

    def test_rejects_negated_relationship(self):
        query = "Which team handles equipment required by the Pine Creek survey?"
        fused = [
            row("survey", "Pine Creek survey requires a blue laser rangefinder."),
            row(
                "crew",
                "Trail crew does not store or check out the blue laser rangefinder.",
            ),
        ]
        self.assertEqual(join_two_record_evidence(query, fused), [])


if __name__ == "__main__":
    unittest.main()
