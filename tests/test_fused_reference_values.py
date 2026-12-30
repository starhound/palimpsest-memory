import unittest

from palimpsest.fused_structured import structured_candidates


def row(id, content, **extra):
    return {"id": id, "content": content, **extra}


class ReferenceValueProjectionTests(unittest.TestCase):
    query = "Could you check ledger reference REF-482 and tell me what value it gives for the east greenhouse hose?"
    good = row(
        "good",
        "Ledger reference REF-482 records that the east greenhouse hose is a brass coupling.",
    )

    def test_projects_value_bound_to_exact_reference_and_subject(self):
        similar = row(
            "similar",
            "Ledger reference REF-4820 records that the east greenhouse hose is a steel fitting.",
        )
        self.assertEqual(
            structured_candidates(self.query, [similar, self.good], {"lexical"}),
            [self.good],
        )

    def test_wrong_field_does_not_satisfy_subject_binding(self):
        wrong = row(
            "wrong",
            "Ledger reference REF-482 records that the east greenhouse latch is a brass coupling.",
        )
        self.assertEqual(structured_candidates(self.query, [wrong], {"lexical"}), [])

    def test_absent_value_is_not_projected(self):
        absent = row(
            "absent",
            "Ledger reference REF-482 records the east greenhouse hose; its value is unavailable.",
        )
        self.assertEqual(structured_candidates(self.query, [absent], {"lexical"}), [])

    def test_related_status_or_other_subject_is_not_a_value(self):
        for detail in (
            "is archived with the east greenhouse hose listed",
            "lists the east greenhouse hose and the latch is blue",
            "records that the east greenhouse hose is",
            "records that the east greenhouse hose is pending",
            "mentions the east greenhouse hose but REF-994 says the east greenhouse hose is copper",
        ):
            with self.subTest(detail=detail):
                self.assertEqual(
                    structured_candidates(
                        self.query,
                        [row("x", "Reference REF-482 " + detail)],
                        {"lexical"},
                    ),
                    [],
                )

    def test_simple_value_lookup(self):
        query = "What value does reference KT-810 give for the beacon height?"
        record = row(
            "target", "Reference KT-810 states that the beacon height is 22 meters."
        )
        self.assertEqual(structured_candidates(query, [record], {"lexical"}), [record])

    def test_hidden_candidate_remains_excluded(self):
        hidden = row(
            "hidden",
            "Ledger reference REF-482 records that the east greenhouse hose is a brass coupling.",
            eligible=False,
            candidate_sources=["lexical"],
        )
        self.assertEqual(structured_candidates(self.query, [hidden], {"lexical"}), [])


if __name__ == "__main__":
    unittest.main()
