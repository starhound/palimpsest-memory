import os
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_aggregate import AggregateConflict, OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from tests.test_opensearch_aggregate import Fixture
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class OpenSearchCandidateServiceTests(unittest.TestCase):
    def setUp(self):
        self.backend = Fixture()
        self.repo = OpenSearchAggregate(self.backend, "synthetic", "candidate-test")
        self.repo.initialize()
        self.service = OpenSearchCandidateService(self.repo)

    def test_final_active_consent_version_can_be_revoked_without_reopening(self):
        actor = 'synthetic-writer'
        def set_policy(version, state='active'):
            return self.service.capture_consent_set(actor=actor, expected_version=version, state=state,
                                                    denied_categories=[], retention='durable',
                                                    existing_history='retain', source='fixture')

        for version in range(1, 500):
            receipt = self.service._consent_default(actor, self.repo.namespace, self.repo.workspace)
            self.repo.create(self.service._consent_id(actor, version), {**receipt, 'version': version, 'explicit': True},
                             request_id=f'fixture-consent-{version}')
        grant = set_policy(499)
        self.assertEqual(grant['version'], 500)
        with self.assertRaises(ValueError):
            set_policy(500)
        revoked = set_policy(500, 'revoked')
        self.assertEqual((revoked['version'], revoked['state']), (501, 'revoked'))
        self.assertEqual(self.service.capture_consent_inspect(actor=actor), revoked)
        with self.assertRaises(PermissionError):
            self.service.capture_automatic('turn', 'synthetic', ['synthetic'], request_id='capture',
                                           owner_actor=actor, expected_consent_actor=actor, expected_consent_version=500)
        with self.assertRaises(ValueError):
            set_policy(501)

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

    def test_authoritative_promotion_is_recalled_by_normal_hybrid_search(self):
        backend = OpenSearchFixture()
        authority = OpenSearchAuthority(backend, Embeddings(), "synthetic", "candidate-test")
        authority.initialize()
        item = self.service.capture("authority-turn", "source", ["Orchid proposal is verified."],
                                    request_id="authority-capture")["candidates"][0]
        authority_calls = []
        original = authority.remember

        def uncertain_commit(*args, **kwargs):
            result = original(*args, **kwargs)
            authority_calls.append(result)
            raise RuntimeError("response lost after authority commit")

        with patch.object(authority, "remember", side_effect=uncertain_commit):
            with self.assertRaisesRegex(RuntimeError, "response lost"):
                self.service.approve_authoritative(item["id"], item["confirmation_sha256"], authority,
                    actor="reviewer", request_id="authority-approve")
        # Native write/readback committed before the simulated lost response, so
        # the normally recallable authority record is already present.
        self.assertEqual([hit["content"] for hit in authority.search("Orchid proposal", 5)],
                         ["Orchid proposal is verified."])
        promoted = self.service.recover_authoritative(item["id"], item["confirmation_sha256"], authority,
                    actor="reviewer", request_id="authority-approve")
        hits = authority.search("Orchid proposal", 5)
        self.assertEqual([hit["content"] for hit in hits], ["Orchid proposal is verified."])
        self.assertEqual(promoted["authority_memory_id"], hits[0]["id"])
        self.assertEqual(len(backend.documents), 1)

    def test_authority_unavailable_after_review_is_hidden_until_recovery(self):
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), "synthetic", "candidate-test")
        authority.initialize()
        item = self.service.capture("offline-turn", "source", ["Nocturne proposal is approved."],
                                    request_id="offline-capture")["candidates"][0]
        with patch.object(authority.embedder, "embed", side_effect=RuntimeError("embedding offline")):
            with self.assertRaisesRegex(RuntimeError, "embedding offline"):
                self.service.approve_authoritative(item["id"], item["confirmation_sha256"], authority,
                    actor="reviewer", request_id="offline-approve")
        self.assertEqual(authority.search("Nocturne proposal", 5), [])
        recovered = self.service.recover_authoritative(item["id"], item["confirmation_sha256"], authority,
                    actor="reviewer", request_id="offline-approve")
        self.assertEqual(recovered["authority_status"], "active")
        self.assertEqual([row["content"] for row in authority.search("Nocturne proposal", 5)],
                         ["Nocturne proposal is approved."])

    def test_authoritative_retry_does_not_replay_a_corrected_activation(self):
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), "synthetic", "candidate-test")
        authority.initialize()
        item = self.service.capture("correct-turn", "source", ["Orchid original proposal."],
                                    request_id="correct-capture")["candidates"][0]
        promoted = self.service.approve_authoritative(item["id"], item["confirmation_sha256"], authority,
                    actor="reviewer", request_id="correct-approve")
        corrected = authority.correct(promoted["authority_memory_id"], "Orchid corrected statement.",
                                      "user-correction", 1)
        self.assertEqual(corrected["revision"], 2)
        with self.assertRaisesRegex(ValueError, "request id is already bound"):
            self.service.recover_authoritative(item["id"], item["confirmation_sha256"], authority,
                    actor="reviewer", request_id="correct-approve")
        self.assertEqual(authority.inspect(promoted["authority_memory_id"])["content"],
                         "Orchid corrected statement.")

    def test_authoritative_retry_never_recreates_a_forgotten_promotion(self):
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), "synthetic", "candidate-test")
        authority.initialize()
        item = self.service.capture("forget-turn", "source", ["Orchid remembered proposal."],
                                    request_id="forget-capture")["candidates"][0]
        promoted = self.service.approve_authoritative(item["id"], item["confirmation_sha256"], authority,
                    actor="reviewer", request_id="forget-approve")
        memory_id = promoted["authority_memory_id"]
        authority.forget(memory_id, 1)
        with self.assertRaisesRegex(ValueError, "request id is already bound"):
            self.service.recover_authoritative(item["id"], item["confirmation_sha256"], authority,
                    actor="reviewer", request_id="forget-approve")
        with self.assertRaisesRegex(ValueError, "memory not available"):
            authority.inspect(memory_id)
        self.assertEqual(authority.search("Orchid remembered", 5), [])

    def test_capture_replay_cannot_add_new_unconfirmed_facts(self):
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

    def test_live_terminal_consent_revocation_has_one_winner(self):
        # Seed through the real aggregate writer, with a short refresh interval
        # on this disposable index only so 499 acknowledged appends are practical.
        self.assertIs(self.backend._request("PUT", "/_settings", {
            "index": {"refresh_interval": "50ms"},
        }).get("acknowledged"), True)
        actor = "synthetic-terminal-writer"
        receipt = self.service._consent_default(actor, self.repo.namespace, self.repo.workspace)
        for version in range(1, 500):
            self.repo.create(self.service._consent_id(actor, version),
                             {**receipt, "version": version, "explicit": True},
                             request_id=f"fixture-consent-{version}")

        def set_policy(version, state, source):
            return self.service.capture_consent_set(actor=actor, expected_version=version,
                state=state, denied_categories=[], retention="durable", existing_history="retain", source=source)

        self.assertEqual(set_policy(499, "active", "fixture")["version"], 500)
        ready_to_write = threading.Barrier(2, timeout=30)
        write = self.repo._write

        def concurrent_create(resource_id, row, previous):
            self.assertEqual(resource_id, self.service._consent_id(actor, 501))
            self.assertIsNone(previous)
            ready_to_write.wait()
            return write(resource_id, row, previous)

        with (patch.object(self.repo, "_write", side_effect=concurrent_create),
              ThreadPoolExecutor(max_workers=2) as pool):
            outcomes = [pool.submit(set_policy, 500, "revoked", source) for source in ("first", "second")]
            confirmed = []
            for outcome in outcomes:
                try:
                    confirmed.append(outcome.result(timeout=60))
                except AggregateConflict:
                    pass

        self.assertEqual(len(confirmed), 1)
        self.assertEqual((confirmed[0]["version"], confirmed[0]["state"]), (501, "revoked"))
        self.assertEqual(self.service.capture_consent_inspect(actor=actor), confirmed[0])
        with self.assertRaises(ValueError):
            set_policy(501, "active", "fixture")

    def test_live_capture_confirmed_promotion_and_recall(self):
        with patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")):
            candidate = self.service.capture("live-turn", "synthetic source", ["synthetic approved statement"], request_id="live-capture")["candidates"][0]
            self.assertEqual(self.service.recall([candidate["id"]]), [])
            self.service.approve(candidate["id"], candidate["confirmation_sha256"], actor="reviewer", request_id="live-approve")
            self.assertEqual([hit["content"] for hit in self.service.recall([candidate["id"]])], ["synthetic approved statement"])
    def test_live_authority_promotion_uses_normal_search_and_forget_is_terminal(self):
        authority_index = "palimpsest-candidate-authority-" + uuid.uuid4().hex
        authority_backend = NativeOpenSearchVectorStore(f"http://127.0.0.1:{int(_PORT)}", authority_index, 2)
        root = authority_backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], "palimpsest-authority-contract-test")
        template = "/_index_template/" + authority_index
        self.addCleanup(authority_backend._request, "DELETE", template, root=True, allow_not_found=True)
        self.assertIs(authority_backend._request("PUT", template, {
            "index_patterns": [authority_index], "template": {"settings": {"number_of_replicas": 0}},
        }, root=True).get("acknowledged"), True)
        self.addCleanup(authority_backend._request, "DELETE", "", allow_not_found=True)
        authority = OpenSearchAuthority(authority_backend, Embeddings(), "candidate-service-test", "synthetic-review")
        authority.initialize()
        with patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")):
            candidate = self.service.capture("live-authority-turn", "synthetic source",
                ["Orchid live authority candidate"], request_id="live-authority-capture")["candidates"][0]
            self.assertEqual(authority.search("Orchid live authority candidate", 5), [])
            promoted = self.service.approve_authoritative(candidate["id"], candidate["confirmation_sha256"],
                authority, actor="reviewer", request_id="live-authority-approve")
            hits = authority.search("Orchid live authority candidate", 5)
            self.assertIn(promoted["authority_memory_id"], [hit["id"] for hit in hits])
            authority.forget(promoted["authority_memory_id"], 1)
            with self.assertRaisesRegex(ValueError, "request id is already bound"):
                self.service.recover_authoritative(candidate["id"], candidate["confirmation_sha256"],
                    authority, actor="reviewer", request_id="live-authority-approve")
            self.assertEqual(authority.search("Orchid live authority candidate", 5), [])


if __name__ == "__main__":
    unittest.main()
