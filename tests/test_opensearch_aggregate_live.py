"""Opt-in contract run against the disposable local OpenSearch cluster."""
import os
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_aggregate import OpenSearchAggregate, AggregateConflict

_PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")


@unittest.skipUnless(_PORT, "requires the disposable loopback OpenSearch node")
class LiveAggregateTests(unittest.TestCase):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail("PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port")
        self.index = "palimpsest-aggregate-contract-" + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f"http://127.0.0.1:{int(_PORT)}", self.index, 2)
        root = self.backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], "palimpsest-authority-contract-test")
        self.assertEqual(root["version"]["distribution"], "opensearch")
        template = "/_index_template/" + self.index
        self.addCleanup(self.backend._request, "DELETE", template, root=True, allow_not_found=True)
        self.assertIs(self.backend._request("PUT", template, {
            "index_patterns": [self.index], "template": {"settings": {"number_of_replicas": 0}},
        }, root=True).get("acknowledged"), True)
        self.addCleanup(self.backend._request, "DELETE", "", allow_not_found=True)
        self.repo = OpenSearchAggregate(self.backend, "synthetic-test", "review-fixtures")
        self.sqlite = patch("sqlite3.connect", side_effect=AssertionError("aggregate must not open SQLite"))
        self.sqlite.start()
        self.addCleanup(self.sqlite.stop)
        self.repo.initialize()

    def test_live_scoped_create_replay_and_atomic_competing_review(self):
        aggregate = self.repo.create("candidate-live-1", {"content": "synthetic claim only"}, request_id="capture-live-1")
        self.assertEqual(self.repo.create("candidate-live-1", {"content": "synthetic claim only"}, request_id="capture-live-1"), aggregate)
        barrier = Barrier(2)
        def approve(actor):
            repository = OpenSearchAggregate(self.backend, "synthetic-test", "review-fixtures")
            barrier.wait(timeout=10)
            try:
                return repository.review("candidate-live-1", expected_revision=1, actor=actor, request_id="review-" + actor)
            except AggregateConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(approve, ("reviewer-a", "reviewer-b")))
        self.assertEqual(sum(result is not None for result in results), 1)
        current = OpenSearchAggregate(self.backend, "synthetic-test", "review-fixtures").get("candidate-live-1")
        self.assertEqual((current["status"], current["revision"], len(current["audit"])), ("reviewed", 2, 1))
        self.assertEqual(current["audit"][0]["operation"], "review")


if __name__ == "__main__":
    unittest.main()
