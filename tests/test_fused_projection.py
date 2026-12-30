import unittest

from palimpsest.fused_structured import structured_candidates


def row(id, content, **extra):
    return {"id": id, "revision": 1, "content": content, **extra}


class StructuredProjectionTests(unittest.TestCase):
    def test_projection_must_bind_value_to_the_subject(self):
        for query, content, supported in (
            (
                "How many crates arrived for order CR-61?",
                "Order CR-61: crates arrived.",
                False,
            ),
            (
                "How many crates arrived for order CR-61?",
                "Order CR-61: crates arrived on 2026-03-04.",
                False,
            ),
            (
                "How many crates arrived for order CR-61?",
                "Order CR-61: 3 trucks arrived with crates.",
                False,
            ),
            (
                "How many crates arrived for order CR-61?",
                "Order CR-61: 19 crates arrived.",
                True,
            ),
            (
                "Why was the tunnel closed on 2026-03-04?",
                "The tunnel closed. Trains stopped due to snow.",
                False,
            ),
            (
                "Why was the tunnel closed on 2026-03-04?",
                "The tunnel was not closed because of flooding.",
                False,
            ),
            (
                "Why was the tunnel closed on 2026-03-04?",
                "The tunnel was closed due to flooding.",
                True,
            ),
            (
                "Where was shipment TS-814 sent?",
                "The Prism shipment, file TS-814, went to Bergen.",
                True,
            ),
            (
                "Where was shipment TS-814 sent?",
                "The shipment TS-814 was sent yesterday.",
                False,
            ),
            (
                "Where was shipment TS-814 sent?",
                "Shipment TS-814 was not sent to Bergen.",
                False,
            ),
        ):
            with self.subTest(query=query, content=content):
                item = row("a", content, temporal_evidence="2026-03-04")
                self.assertEqual(
                    structured_candidates(query, [item], {"lexical", "temporal"}),
                    [item] if supported else [],
                )

    def test_projection_pairs_require_requested_detail_and_preserve_anchor(self):
        cases = (
            (
                "What caused the kiln shutdown on 2026-03-04?",
                "Kiln shutdown was caused by a cooling-pump failure.",
                True,
            ),
            (
                "What caused the kiln shutdown on 2026-03-04?",
                "Kiln shutdown occurred on 2026-03-04.",
                False,
            ),
            (
                "Why was the archive transfer delayed on 2026-03-04?",
                "Archive transfer was delayed because the checksum failed.",
                True,
            ),
            (
                "Why was the archive transfer delayed on 2026-03-04?",
                "Archive transfer was delayed on 2026-03-04.",
                False,
            ),
            (
                "Which vessel reached the dock on 2026-03-04?",
                "Vessel Northwind reached the dock.",
                True,
            ),
            (
                "Which vessel reached the dock on 2026-03-04?",
                "Vessel Northwind was scheduled to reach the dock.",
                False,
            ),
            (
                "What was the measured salinity for tank QZ-41?",
                "Tank QZ-41 salinity measured 31 ppt.",
                True,
            ),
            (
                "What was the measured salinity for tank QZ-41?",
                "Tank QZ-41 was inspected.",
                False,
            ),
            (
                "Which batch passed sterility testing on 2026-03-04?",
                "Batch LM-8 passed sterility testing.",
                True,
            ),
            (
                "Which batch passed sterility testing on 2026-03-04?",
                "Batch LM-8 was scheduled for sterility testing.",
                False,
            ),
            (
                "Who authorized the bridge closure for case BR-72?",
                "Case BR-72 bridge closure was authorized by Imani.",
                True,
            ),
            (
                "Who authorized the bridge closure for case BR-72?",
                "Case BR-72 bridge closure was discussed.",
                False,
            ),
            (
                "What was the cause of the turbine vibration on 2026-03-04?",
                "Turbine vibration was caused by a loose bearing.",
                True,
            ),
            (
                "What was the cause of the turbine vibration on 2026-03-04?",
                "Turbine vibration was recorded on 2026-03-04.",
                False,
            ),
            (
                "Who signed consent form PT-91?",
                "Consent form PT-91 was signed by Dr. Imani.",
                True,
            ),
            (
                "Who signed consent form PT-91?",
                "Consent form PT-91 was prepared for signature.",
                False,
            ),
            ("What color was fiber spool SP-7?", "Fiber spool SP-7 is blue.", True),
            (
                "What color was fiber spool SP-7?",
                "Fiber spool SP-7 was inspected.",
                False,
            ),
            (
                "How many crates arrived for order CR-61?",
                "Order CR-61: 12 crates arrived.",
                True,
            ),
            (
                "How many crates arrived for order CR-61?",
                "Order CR-61 crates were dispatched.",
                False,
            ),
            (
                "Which permit was renewed on 2026-03-04?",
                "Permit PE-14 was renewed.",
                True,
            ),
            (
                "Which permit was renewed on 2026-03-04?",
                "Permit PE-14 renewal was planned.",
                False,
            ),
            (
                "Who authored manuscript MS-22?",
                "Manuscript MS-22 was authored by K. Okafor.",
                True,
            ),
            (
                "Who authored manuscript MS-22?",
                "Manuscript MS-22 was catalogued by K. Okafor.",
                False,
            ),
        )
        for index, (query, content, supported) in enumerate(cases):
            with self.subTest(query=query, content=content):
                evidence = row(str(index), content, temporal_evidence="2026-03-04")
                expected = [evidence] if supported else []
                self.assertEqual(
                    structured_candidates(query, [evidence], {"temporal", "lexical"}),
                    expected,
                )

    def test_calendar_membership_does_not_turn_prose_date_into_event_date(self):
        event = row(
            "event",
            "Harbor ferry departed after a fog warning.",
            temporal_evidence="2026-03-04",
        )
        prose = row(
            "prose",
            "Harbor ferry logs mention March 4, 2026, as an archive date.",
            temporal_evidence="2026-03-04",
        )
        query = "Why did the Harbor ferry depart on 2026-03-04?"
        self.assertEqual(
            structured_candidates(query, [event, prose], {"temporal", "lexical"}),
            [],
        )

    def test_history_projection_requires_change_not_merely_a_date(self):
        changed = row(
            "changed",
            "Pump seal was replaced after leakage.",
            temporal_evidence="2026-03-04",
        )
        unchanged = row(
            "unchanged",
            "Pump seal inspection notes mention leakage.",
            temporal_evidence="2026-03-04",
        )
        query = "What changed about the pump seal on 2026-03-04?"
        self.assertEqual(
            structured_candidates(query, [unchanged, changed], {"temporal", "lexical"}),
            [changed],
        )

    def test_plain_dated_lookup_remains_supported(self):
        target = row(
            "target", "Northwind arrived at Pier 6.", temporal_evidence="2026-03-04"
        )
        other = row(
            "other",
            "Northwind inspection was completed.",
            temporal_evidence="2026-03-05",
        )
        self.assertEqual(
            structured_candidates(
                "What happened to Northwind on 2026-03-04?",
                [other, target],
                {"temporal", "lexical"},
            ),
            [target],
        )


if __name__ == "__main__":
    unittest.main()
