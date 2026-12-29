import unittest

from palimpsest.fused_relations import retrieve_two_hop


def row(ident, content, **extra):
    return {
        "id": ident,
        "revision": 1,
        "content": content,
        "candidate_sources": ["lexical"],
        "lane_status": {"lexical": "available", "dense": "available"},
        "lexical_match_score": 0.7,
        **extra,
    }


class FusedRelationTests(unittest.TestCase):
    def test_indirect_role_via_specific_shared_object_and_predicates(self):
        rows = [
            row("a", "The Atlas survey requires a thermal camera."),
            row("b", "Rin's field team stores the thermal camera."),
        ]
        result = retrieve_two_hop(
            "Which team stores equipment required by the Atlas survey?", rows
        )
        self.assertEqual([r["id"] for r in result], ["a", "b"])
        self.assertIn("lexical_match_score", result[0])
        self.assertEqual(result[0]["lane_status"]["dense"], "available")

    def test_location_join_uses_bridge_not_predicate_overlap(self):
        rows = [
            row("a", "The archive room is located in Building Cedar."),
            row("b", "Mika manages access to Building Cedar."),
        ]
        self.assertEqual(
            [
                r["id"]
                for r in retrieve_two_hop(
                    "Who manages access to the building where archive room is located?",
                    rows,
                )
            ],
            ["a", "b"],
        )
        bad = [
            row("x", "One device manages access."),
            row("y", "Another device manages access."),
        ]
        self.assertEqual(retrieve_two_hop("Who manages access to building?", bad), [])

    def test_implicit_join_reaches_actual_candidate_128_and_preserves_metadata(self):
        distractors = [
            row(str(i), f"Unrelated note {i} about routine maintenance.")
            for i in range(24)
        ]
        rows = distractors + [
            row("x", "Project Juniper requires a thermal camera."),
            row("y", "Rin's field team stores the thermal camera."),
        ]
        result = retrieve_two_hop(
            "Which team stores equipment required by Project Juniper?", rows
        )
        self.assertEqual([r["id"] for r in result], ["x", "y"])
        self.assertEqual(result[1]["lexical_match_score"], 0.7)

    def test_explicit_shared_reference_requires_independent_anchors_both_sides(self):
        rows = [
            row(
                "a", "Invoice authorizes crate for project Morrow Quay, reference K01."
            ),
            row("b", "Receipt locates crate in archive, reference K01."),
        ]
        result = retrieve_two_hop(
            "Join crate authorization on invoice to receipt giving location.", rows
        )
        self.assertEqual([r["id"] for r in result], ["a", "b"])
        insufficient = [
            row("a", "Invoice authorizes crate, reference K01."),
            row("b", "Receipt locates crate, reference K01."),
        ]
        self.assertEqual(retrieve_two_hop("Join invoice receipt.", insufficient), [])

    def test_reference_mismatch_negation_conflict_and_ambiguity_fail_closed(self):
        query = "Join crate authorization invoice receipt location."
        mismatch = [
            row("a", "Invoice authorizes crate, reference K01."),
            row("b", "Receipt locates crate, reference K02."),
        ]
        self.assertEqual(retrieve_two_hop(query, mismatch), [])
        negative = [
            row("a", "Invoice authorizes crate, reference K01."),
            row("b", "Receipt does not locate crate, reference K01."),
        ]
        self.assertEqual(retrieve_two_hop(query, negative), [])
        contradictory = [
            row("a", "Invoice authorizes crate, reference K01."),
            row(
                "b",
                "Receipt locates crate, reference K01; however it does not locate crate.",
            ),
        ]
        self.assertEqual(retrieve_two_hop(query, contradictory), [])
        conflict = [
            row("a", "Invoice authorizes crate, reference K01."),
            row("b", "Receipt locates crate, reference K01."),
            row("c", "Duplicate receipt locates crate, reference K01."),
        ]
        self.assertEqual(retrieve_two_hop(query, conflict), [])

    def test_requires_real_fused_metadata_and_respects_bound(self):
        raw = {
            "id": "a",
            "revision": 1,
            "content": "Project Juniper uses Kestrel protocol.",
        }
        self.assertEqual(
            retrieve_two_hop(
                "Who administers protocol used by Project Juniper?", [raw]
            ),
            [],
        )
        complete = [row(str(i), f"unrelated item {i}") for i in range(129)]
        self.assertEqual(retrieve_two_hop("query with enough words", complete), [])

    def test_conflicting_reference_cannot_fall_back_to_shared_prose(self):
        pair = [
            row("a", "Case 5: Invoice authorizes crate at Amber Wharf, reference K01."),
            row("b", "Case 5: Receipt locates crate at Amber Wharf, reference K02."),
        ]
        self.assertEqual(
            retrieve_two_hop(
                "Join invoice crate authorization to receipt location.", pair
            ),
            [],
        )

    def test_bridge_cannot_supply_unsupported_field_or_wrong_subject(self):
        pair = [
            row("a", "The Atlas survey requires a thermal camera."),
            row("b", "Rin's field team stores the thermal camera."),
        ]
        for query in (
            "What is the price of equipment the team stores for the Atlas survey?",
            "Which team stores equipment required by the Beacon survey?",
        ):
            with self.subTest(query=query):
                self.assertEqual(retrieve_two_hop(query, pair), [])

    def test_differing_object_modifiers_prevent_join(self):
        pair = [row("a", "The Atlas survey requires a red thermal camera."),
                row("b", "The field team stores a blue thermal camera.")]
        self.assertEqual(retrieve_two_hop(
            "Which team stores equipment required by the Atlas survey?", pair), [])

    def test_question_is_not_an_assertion(self):
        pair = [
            row("a", "Does the Atlas survey require a thermal camera?"),
            row("b", "Rin's field team stores the thermal camera."),
        ]
        self.assertEqual(
            retrieve_two_hop(
                "Which team stores equipment required by the Atlas survey?", pair
            ),
            [],
        )
