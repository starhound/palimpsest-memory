import threading
import os
import uuid
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from palimpsest.opensearch_aggregate import OpenSearchAggregate, AggregateConflict
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from tests.test_opensearch_aggregate import Fixture


class OpenSearchCandidateServiceTests(unittest.TestCase):
    def setUp(self):
        self.backend = Fixture()
        self.repo = OpenSearchAggregate(self.backend, "synthetic", "candidate-test")
        self.repo.initialize()
        self.service = OpenSearchCandidateService(self.repo)

    def test_capture_replay_inspection_and_confirmation_bound_approval(self):
        with patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")):
            captured = self.service.capture("turn-1", "source text", ["A reviewed claim"], request_id="cap-1")
            self.assertEqual(self.service.capture("turn-1", "source text", ["A reviewed claim"], request_id="cap-1"), captured)
            candidate = captured["candidates"][0]
            self.assertEqual(self.service.inspect(candidate["id"])["status"], "pending")
            with self.assertRaises(ValueError):
                self.service.approve(candidate["id"], "0" * 64, actor="reviewer", request_id="bad")
            approved = self.service.approve(candidate["id"], candidate["confirmation_sha256"], actor="reviewer", request_id="approve-1")
            self.assertEqual(approved["status"], "approved")
            self.assertEqual([row["content"] for row in self.service.recall([candidate["id"]])], ["A reviewed claim"])

    def test_unconfirmed_rejected_and_staged_candidates_never_enter_recall(self):
        captured = self.service.capture("turn-2", "source", ["pending claim", "rejected claim"], request_id="cap-2")
        pending, rejected = [item["id"] for item in captured["candidates"]]
        self.service.reject(rejected, actor="reviewer", request_id="reject-1")
        self.assertEqual(self.service.recall([pending, rejected]), [])
        with self.assertRaises(ValueError):
            self.service.approve(rejected, "0" * 64, actor="reviewer", request_id="approve-rejected")
        self.assertEqual(self.service.recall([pending, rejected]), [])

    def test_capture_retry_cannot_add_new_unconfirmed_facts(self):
        self.service.capture('turn-1', 'source', ['first proposal'], request_id='capture')
        with self.assertRaises(AggregateConflict):
            self.service.capture('turn-1', 'source', ['substituted proposal'], request_id='capture')

    def test_review_request_is_bound_and_confirmed_content_cannot_be_substituted(self):
        candidate = self.service.capture('turn-1', 'source', ['confirmed text'], request_id='capture')['candidates'][0]
        ident, sha = candidate['id'], candidate['confirmation_sha256']
        self.service.approve(ident, sha, actor='reviewer', request_id='approve')
        with self.assertRaises(AggregateConflict):
            self.service.approve(ident, sha, actor='reviewer', request_id='different-request')
        row = self.backend.docs[self.repo._doc_id(candidate['memory_id'])]['_source']
        row['payload']['content'] = 'different from reviewed text'
        self.assertEqual(self.service.recall([ident]), [])

    def test_interrupted_promotion_is_hidden_and_recovery_activates(self):
        candidate = self.service.capture("turn-3", "source", ["recoverable claim"], request_id="cap-3")["candidates"][0]
        original = self.service._activate_memory
        with patch.object(self.service, "_activate_memory", side_effect=RuntimeError("simulated interruption")):
            with self.assertRaises(RuntimeError):
                self.service.approve(candidate["id"], candidate["confirmation_sha256"], actor="r", request_id="approve-3")
        self.assertEqual(self.service.inspect(candidate["id"])["status"], "approved")
        self.assertEqual(self.service.recall([candidate["id"]]), [])
        self.service._activate_memory = original
        self.assertEqual(self.service.recover([candidate["id"]]), 1)
        self.assertEqual([row["content"] for row in self.service.recall([candidate["id"]])], ["recoverable claim"])

    def test_interruption_after_staging_is_hidden_and_retry_finishes(self):
        candidate = self.service.capture("turn-5", "source", ["staged claim"], request_id="cap-5")["candidates"][0]
        original = self.repo.review
        def fail_candidate_review(resource_id, **kwargs):
            if resource_id == candidate["id"]:
                raise RuntimeError("interrupted after staging")
            return original(resource_id, **kwargs)
        with patch.object(self.repo, "review", side_effect=fail_candidate_review):
            with self.assertRaises(RuntimeError):
                self.service.approve(candidate["id"], candidate["confirmation_sha256"], actor="r", request_id="approve-5")
        memory_id = self.service.inspect(candidate["id"])["memory_id"]
        self.assertEqual(self.repo.get(memory_id)["status"], "pending")
        self.assertEqual(self.service.recall([candidate["id"]]), [])
        self.service.approve(candidate["id"], candidate["confirmation_sha256"], actor="r", request_id="approve-5")
        self.assertEqual([row["content"] for row in self.service.recall([candidate["id"]])], ["staged claim"])

    def test_concurrent_approval_has_one_winner(self):
        item = self.service.capture("turn-4", "source", ["one claim"], request_id="cap-4")["candidates"][0]
        barrier = threading.Barrier(2)
        def approve(actor):
            barrier.wait(timeout=5)
            try:
                return self.service.approve(item["id"], item["confirmation_sha256"], actor=actor, request_id="review-" + actor)
            except AggregateConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(approve, ["a", "b"]))
        self.assertEqual(sum(result is not None for result in outcomes), 1)
        self.assertEqual(len(self.service.recall([item["id"]])), 1)


_PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")


@unittest.skipUnless(_PORT, "requires disposable loopback OpenSearch")
class LiveCandidateServiceTests(unittest.TestCase):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail("PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port")
        self.index = "palimpsest-candidate-service-contract-" + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f"http://127.0.0.1:{int(_PORT)}", self.index, 2)
        root = self.backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], "palimpsest-authority-contract-test")
        template = "/_index_template/" + self.index
        self.addCleanup(self.backend._request, "DELETE", template, root=True, allow_not_found=True)
        self.assertIs(self.backend._request("PUT", template, {
            "index_patterns": [self.index], "template": {"settings": {"number_of_replicas": 0}},
        }, root=True).get("acknowledged"), True)
        self.addCleanup(self.backend._request, "DELETE", "", allow_not_found=True)
        self.repo = OpenSearchAggregate(self.backend, "candidate-service-test", "synthetic-review")
        self.service = OpenSearchCandidateService(self.repo)
        with patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")):
            self.repo.initialize()

    def test_live_capture_confirmed_promotion_and_recall(self):
        with patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")):
            candidate = self.service.capture("live-turn", "synthetic source", ["synthetic approved statement"], request_id="live-capture")["candidates"][0]
            self.assertEqual(self.service.recall([candidate["id"]]), [])
            self.service.approve(candidate["id"], candidate["confirmation_sha256"], actor="reviewer", request_id="live-approve")
            self.assertEqual([hit["content"] for hit in self.service.recall([candidate["id"]])], ["synthetic approved statement"])


if __name__ == "__main__":
    unittest.main()
