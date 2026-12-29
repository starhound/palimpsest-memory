import unittest

from palimpsest.fused_structured import structured_candidates


def row(id, content, **extra):
    return {"id": id, "revision": 1, "content": content, **extra}


class StructuredCandidatesTests(unittest.TestCase):
    def test_exact_lookup_modifiers_and_booking_code_keep_the_subject(self):
        item = row("a", "Booking PX-405 for project Alder uses room Elm-9.")
        other = row("b", "Booking PX-405 for project Spruce uses room Oak-3.")
        for query in (
            "Find the exact entry for project Alder PX-405.",
            "Look up the exact booking PX-405 for project Alder.",
            "Which room is booked under project Alder, code PX-405?",
        ):
            with self.subTest(query=query):
                self.assertEqual(structured_candidates(query, [other, item], {"lexical"}), [item])
        for query in (
            "What is the exact cost for project Alder PX-405?",
            "What is the entry code for project Alder PX-405?",
            "Which room is booked under project Maple, code PX-405?",
        ):
            with self.subTest(query=query):
                self.assertEqual(structured_candidates(query, [item], {"lexical"}), [])

    def test_dated_opening_time_requires_a_clock_not_just_a_day(self):
        item = row("a", "Pool bulletin: Tuesday doors open at 09:30.", temporal_evidence="2024-01-09")
        other = row("b", "Pool bulletin: Tuesday doors open, time unknown.", temporal_evidence="2024-01-09")
        query = "What was the pool's Tuesday opening time in its 2024-01-09 bulletin?"
        self.assertEqual(structured_candidates(query, [other, item], {"temporal", "lexical"}), [item])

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

    def test_lookup_projection_preserves_qualifiers_and_timestamps(self):
        item = row(
            "a",
            "RV-805: a pressure switch was replaced.",
            temporal_evidence="2024-01-10",
        )
        other = row(
            "b", "RV-8051: scheduled for 2024-01-10.", temporal_evidence="2024-01-09"
        )
        for question in (
            "Retrieve the entry for RV-805",
            "What does RV-805 refer to?",
            "What is the record with identifier RV-805?",
            "Which record was entered on 2024-01-10?",
            "What was the event dated January 10, 2024?",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    structured_candidates(
                        question, [other, item], {"lexical", "temporal"}
                    ),
                    [item],
                )
        for question in (
            "What does the record for RV-805 say about cost?",
            "Who entered RV-805?",
            "What date was RV-805 entered?",
            "Which generator record was entered on 2024-01-10?",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    structured_candidates(question, [item], {"lexical", "temporal"}), []
                )

    def test_schedule_is_content_not_record_time(self):
        entry = row(
            "a",
            "Keel inspection is scheduled for 2026-10-01.",
            temporal_evidence="2026-02-11",
        )
        other = row(
            "b",
            "Keel inspection cancelled on 2026-10-01.",
            temporal_evidence="2026-10-01",
        )
        lanes = {"lexical", "temporal"}
        self.assertEqual(
            structured_candidates(
                "Which Keel inspection was planned for 2026-10-01?",
                [other, entry],
                lanes,
            ),
            [entry],
        )
        self.assertEqual(
            structured_candidates(
                "Which Keel record was entered on 2026-10-01?", [other, entry], lanes
            ),
            [other],
        )

    def test_schedule_requires_local_affirmative_subject(self):
        query = "Which Keel inspection was planned for 2026-10-01?"
        lanes = {"lexical", "temporal"}
        for text in (
            "Keel inspection was discussed. Boiler work is scheduled for 2026-10-01.",
            "Keel inspection was discussed; boiler work is scheduled for 2026-10-01.",
            "Keel inspection was discussed and boiler work is scheduled for 2026-10-01.",
            "Keel inspection is not scheduled for 2026-10-01.",
            "Keel inspection was scheduled for 2026-09-30, boiler work for 2026-10-01.",
            "Keel inspection is scheduled for 2026-09-30. Boiler inspection is scheduled for 2026-10-01.",
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    structured_candidates(query, [row("x", text)], lanes), []
                )
        target = row(
            "y",
            "Boiler work was discussed. Keel inspection is scheduled for October 1, 2026.",
        )
        self.assertEqual(structured_candidates(query, [target], lanes), [target])

    def test_schedule_field_may_inherit_only_the_immediate_subject(self):
        target = row(
            "a", "Ticket XY-43 for Orion. The planned visit date is 2026-10-01."
        )
        wrong = row(
            "b",
            "Orion was discussed. Ticket XY-45 for Delta. The planned visit date is 2026-10-01.",
        )
        other = row(
            "c", "Ticket XY-43 for Orion. The planned Delta visit date is 2026-10-01."
        )
        self.assertEqual(
            structured_candidates(
                "Which Orion visit was scheduled for 2026-10-01?",
                [wrong, target, other],
                {"lexical", "temporal"},
            ),
            [target],
        )

    def test_non_structured_query_returns_none(self):
        self.assertIsNone(
            structured_candidates("Tell me about project planning", [], {"lexical"})
        )


if __name__ == "__main__":
    unittest.main()
