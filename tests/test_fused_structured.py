import unittest

from palimpsest.fused_structured import structured_candidates


def row(id, content, **extra):
    return {"id": id, "revision": 1, "content": content, **extra}


class StructuredCandidatesTests(unittest.TestCase):
    def test_identifier_query_survives_unrelated_dense_order(self):
        target = row(
            "target", "Ticket AB-123 was assigned to Mira", dense_similarity=0.01
        )
        distractor = row("distractor", "Unrelated notes", dense_similarity=0.99)
        self.assertEqual(
            structured_candidates(
                "What happened to ticket AB-123?",
                [distractor, target],
                {"dense", "lexical"},
            ),
            [target],
        )

    def test_mixed_identifiers_require_all_literals(self):
        a = row("a", "Case ZX-71 belongs to Nora", candidate_sources=["lexical"])
        b = row(
            "b",
            "Case ZX-71 and ref Q4-902 belong to Nora",
            candidate_sources=["entity"],
        )
        self.assertEqual(
            structured_candidates(
                "What about ZX-71 and Q4-902?", [a, b], {"lexical", "entity"}
            ),
            [b],
        )

    def test_wrapped_date_subject_requires_event_metadata_not_same_day_text(self):
        good = row(
            "g",
            "Team met at the summit",
            temporal_evidence="2026-04-12",
            candidate_sources=["temporal"],
        )
        distractor = row(
            "d",
            "April 12 is mentioned in this unrelated note",
            temporal_evidence="2026-04-12",
            candidate_sources=["temporal"],
        )
        result = structured_candidates(
            "When did the team meet on 2026-04-12?", [distractor, good], {"temporal"}
        )
        self.assertEqual(result, [good])

    def test_missing_attribute_vs_lookup_intent_and_disabled_lane(self):
        rows = [row("a", "Project Orion owner is Jo", candidate_sources=["lexical"])]
        self.assertIsNone(
            structured_candidates("Who owns Project Orion?", rows, {"lexical"})
        )
        self.assertEqual(
            structured_candidates(
                "What happened on 2026-04-12?",
                [row("d", "event", temporal_evidence="2026-04-12")],
                {"lexical"},
            ),
            [],
        )

    def test_literal_does_not_supply_missing_attribute_or_match_a_prefix(self):
        rows = [row("a", "Transit record AX-791 was scanned.")]
        for q in ("AX-79", "Who owns AX-791?", "What is the cost of AX-791?"):
            with self.subTest(q=q):
                self.assertEqual(structured_candidates(q, rows, {"lexical"}), [])
        self.assertEqual(structured_candidates("AX-791", rows, {"dense"}), [])

    def test_identifier_is_literal_but_generic_question_carriers_are_not_required(self):
        target = row("a", "Purchase order PO-6628 belongs to Northstar Calibration.")
        for query in (
            "Which purchase order belongs to PO-6628?",
            "Please look up purchase order PO-6628 for me",
            "Do you know the purchase order for PO-6628?",
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    structured_candidates(query, [target], {"lexical"}), [target]
                )

    def test_identifier_requires_requested_attribute(self):
        target = row("a", "PO-6628 belongs to Northstar Calibration.")
        for query in ("What is the cost of PO-6628?", "Who owns PO-6628?"):
            with self.subTest(query=query):
                self.assertEqual(
                    structured_candidates(query, [target], {"lexical"}), []
                )

    def test_calendar_metadata_needs_real_subject_and_not_date_mention(self):
        event = row(
            "a",
            "The team postponed the Harbor sensor rollout.",
            temporal_evidence="2026-01-14",
            event_timestamp="2026-01-14T10:30:00Z",
        )
        prose = row(
            "b",
            "On 2026-01-14, routine notes were filed.",
            temporal_evidence="2026-01-14",
            event_timestamp="2026-01-14T10:30:00Z",
        )
        self.assertEqual(
            structured_candidates(
                "What happened on 2026-01-14?", [event, prose], {"temporal"}
            ),
            [event, prose],
        )
        self.assertEqual(
            structured_candidates(
                "What happened to the Harbor rollout on 2026-01-14?",
                [event, prose],
                {"temporal"},
            ),
            [event],
        )

    def test_identifier_accepts_inflection_but_not_unrelated_attribute(self):
        item = row("a", "Package RL-802 shipped to Tacoma.")
        for question in (
            "Where did package RL-802 ship?",
            "Where was package RL-802 sent?",
        ):
            self.assertEqual(
                structured_candidates(question, [item], {"lexical"}), [item]
            )
        self.assertEqual(
            structured_candidates("What date did RL-802 ship?", [item], {"lexical"}), []
        )

    def test_generic_event_question_does_not_use_unbound_prose(self):
        event = row("a", "A bridge closed.", temporal_evidence="2025-06-09")
        prose = row("b", "A bridge closed on 2025-06-09.")
        self.assertEqual(
            structured_candidates(
                "What was recorded on 2025-06-09?", [event, prose], {"temporal"}
            ),
            [event],
        )

    def test_non_structured_query_returns_none(self):
        self.assertIsNone(
            structured_candidates("Tell me about project planning", [], {"lexical"})
        )


if __name__ == "__main__":
    unittest.main()
