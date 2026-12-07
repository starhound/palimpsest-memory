import unittest

from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class OpenSearchQuerySupportGateTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), "synthetic", "query-support")
        self.store.initialize()

    def test_semantic_recall_cannot_answer_a_missing_slot(self):
        memory = self.store.remember(
            "Copper Orchid owner is Mira.", "synthetic-fixture", request_id="owner"
        )

        results = self.store.search("Copper Orchid owner backup encryption key", 5)

        self.assertNotIn(memory["id"], [row["id"] for row in results])

    def test_supported_query_remains_recallable(self):
        memory = self.store.remember(
            "Copper Orchid owner is Mira.", "synthetic-fixture", request_id="owner"
        )

        results = self.store.search("Who owns Copper Orchid?", 5)

        self.assertIn(memory["id"], [row["id"] for row in results])

    def test_chunk_recall_cannot_bypass_support_for_the_full_query(self):
        memory = self.store.remember(
            "Copper Orchid owner is Mira.", "synthetic-fixture", request_id="owner"
        )
        query = "Copper Orchid owner " + "unrelated-context " * 100

        results = self.store.search(query, 5)

        self.assertNotIn(memory["id"], [row["id"] for row in results])

    def test_temporal_revision_recall_obeys_the_same_support_gate(self):
        memory = self.store.remember(
            "Copper Orchid owner is Mira.", "synthetic-fixture",
            request_id="owner", t_valid="2024-01-01T00:00:00Z",
        )

        results = self.store.search(
            "Copper Orchid owner backup encryption key", 5,
            as_of="2024-06-01T00:00:00Z",
        )

        self.assertNotIn(memory["id"], [row["id"] for row in results])


if __name__ == "__main__":
    unittest.main()
