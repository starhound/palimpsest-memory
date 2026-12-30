"""Native contrasts for affirmative nominal-link composition."""

import unittest

from palimpsest.fused_relations import retrieve_two_hop


def row(ident, content, *, eligible=True):
    return {
        "id": ident,
        "revision": 1,
        "content": content,
        "candidate_sources": ["lexical", "dense"],
        "lane_status": {"lexical": "available", "dense": "available"},
        "eligible": eligible,
    }


class NominalLinkCompositionTests(unittest.TestCase):
    def test_affirmative_nominal_link_joins_subject_and_endpoint_identity(self):
        rows = [
            row(
                "choice",
                "The reading club voted for the short-story collection as its winter pick.",
            ),
            row("title", "The collection is titled Lanterns After Rain."),
        ]
        result = retrieve_two_hop(
            "What is the winter reading club selection called?", rows
        )
        self.assertEqual([item["id"] for item in result], ["choice", "title"])

    def test_shared_noun_without_affirmative_link_is_not_enough(self):
        rows = [
            row(
                "choice",
                "The reading club voted for the short-story collection as its winter pick.",
            ),
            row("title", "The collection's title was never recorded."),
        ]
        self.assertEqual(
            retrieve_two_hop("What is the winter reading club selection called?", rows),
            [],
        )

    def test_wrong_subject_identity_does_not_join_same_nominal_endpoint(self):
        rows = [
            row(
                "choice",
                "The reading club voted for the short-story collection as its winter pick.",
            ),
            row("title", "The summer collection is titled Lanterns After Rain."),
        ]
        self.assertEqual(
            retrieve_two_hop("What is the winter reading club selection called?", rows),
            [],
        )

    def test_ambiguous_endpoint_and_negation_abstain(self):
        first = row(
            "choice",
            "The reading club voted for the short-story collection as its winter pick.",
        )
        for endpoint in (
            "The collection is titled Lanterns After Rain and Winter Glass.",
            "The collection is not titled Lanterns After Rain.",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(
                    retrieve_two_hop(
                        "What is the winter reading club selection called?",
                        [first, row("title", endpoint)],
                    ),
                    [],
                )


if __name__ == "__main__":
    unittest.main()
