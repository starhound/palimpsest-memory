import copy
import hashlib
import json
import os
import threading
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from palimpsest.opensearch_aggregate import (
    AggregateConflict, AggregateEvidenceKeyUnavailable, EVIDENCE_KEY_BYTES,
    OpenSearchAggregate, load_evidence_key_file)
from palimpsest.native_search_backends import NativeOpenSearchVectorStore


class Fixture:
    index = 'aggregate-fixture'
    _lifecycle_ack = NativeOpenSearchVectorStore._lifecycle_ack
    def __init__(self):
        self.mapping = None
        self.docs = {}
        self.seq = 0
        self.lock = threading.Lock()

    def _request(self, method, path, body=None, **kwargs):
        route, _, query = path.partition('?')
        if route == '/' and kwargs.get('root'):
            return {'cluster_uuid': 'fixture-cluster', 'version': {'distribution': 'opensearch'}}
        if route == '':
            if method == 'PUT':
                self.mapping = copy.deepcopy(body['mappings'])
                return {'acknowledged': True}
            return {self.index: {'mappings': self.mapping, 'aliases': {}, 'settings': {'index': {'uuid': 'fixture-index', 'knn': 'true', 'knn.derived_source.enabled': 'false'}}}} if self.mapping else {'status': 404, 'error': {'type': 'index_not_found_exception'}}
        ident = route.split('/')[-1]
        if method == 'GET':
            return copy.deepcopy(self.docs.get(ident, {'_id': ident, '_index': self.index, 'found': False}))
        with self.lock:
            current = self.docs.get(ident)
            if route.startswith('/_create/') and current:
                raise AggregateConflict('exists')
            if current:
                if f'if_seq_no={current["_seq_no"]}' not in query or f'if_primary_term={current["_primary_term"]}' not in query:
                    raise AggregateConflict('CAS')
            seq = self.seq
            self.seq += 1
            self.docs[ident] = {'found': True, '_id': ident, '_index': self.index, '_source': copy.deepcopy(body), '_seq_no': seq, '_primary_term': 1}
            return {'result': 'updated' if current else 'created', '_index': self.index, '_id': ident, '_seq_no': seq, '_primary_term': 1, '_shards': {'failed': 0, 'successful': 1, 'total': 1}}


class AggregateTests(unittest.TestCase):
    def setUp(self):
        self.backend = Fixture()
        self.repo = OpenSearchAggregate(self.backend, 'synthetic-ns', 'synthetic-ws')
        self.repo.initialize()

    def test_scoped_create_replay_update_and_no_sqlite(self):
        with patch('sqlite3.connect', side_effect=AssertionError('SQLite forbidden')):
            created = self.repo.create('candidate-1', {'content': 'synthetic claim'}, request_id='capture-1')
            self.assertEqual(self.repo.create('candidate-1', {'content': 'synthetic claim'}, request_id='capture-1'), created)
            updated = self.repo.update('candidate-1', expected_revision=1, changes={'label': 'checked'}, request_id='update-1')
        self.assertEqual(updated['revision'], 2)
        self.assertEqual(updated['payload']['label'], 'checked')
        self.assertEqual(self.repo.create('candidate-1', {'content': 'synthetic claim'}, request_id='capture-1'), updated)
        with self.assertRaises(AggregateConflict):
            self.repo.create('candidate-1', {'content': 'different claim'}, request_id='capture-1')
        with self.assertRaises(ValueError):
            OpenSearchAggregate(self.backend, 'other-ns', 'synthetic-ws').get('candidate-1')

    def test_review_transition_and_audit_are_one_cas_aggregate(self):
        self.repo.create('candidate-1', {'content': 'synthetic claim'}, request_id='capture-1')
        reviewed = self.repo.review('candidate-1', expected_revision=1, actor='reviewer-a', request_id='review-1')
        self.assertEqual(reviewed['status'], 'reviewed')
        self.assertEqual(len(reviewed['audit']), 1)
        self.assertEqual(reviewed['audit'][0]['actor'], 'reviewer-a')
        self.assertEqual(self.repo.review('candidate-1', expected_revision=1, actor='reviewer-a', request_id='review-1'), reviewed)
        with self.assertRaises(AggregateConflict):
            self.repo.review('candidate-1', expected_revision=1, actor='reviewer-b', request_id='review-2')
        self.assertEqual(len(self.repo.get('candidate-1')['audit']), 1)

    def test_malformed_remote_state_cannot_be_read_replayed_or_mutated(self):
        self.repo.create('candidate-1', {'content': 'synthetic claim'}, request_id='capture-1')
        saved = next(iter(self.backend.docs.values()))['_source']
        original = copy.deepcopy(saved)
        for changes in ({'status': {'unexpected': True}}, {'created_at': None},
                        {'audit': [{'request_id': 'incomplete'}]}, {'create_digest': 'malformed'}):
            saved.clear()
            saved.update(original, **changes)
            with self.subTest(changes=changes):
                for operation in (
                    lambda: self.repo.get('candidate-1'),
                    lambda: self.repo.create('candidate-1', {'content': 'synthetic claim'}, request_id='capture-1'),
                    lambda: self.repo.review('candidate-1', expected_revision=1, actor='reviewer', request_id='r'),
                ):
                    with self.assertRaisesRegex(RuntimeError, 'invalid scoped aggregate readback'):
                        operation()

    def test_review_receipt_binds_original_revision(self):
        self.repo.create('candidate-1', {'content': 'synthetic claim'}, request_id='capture-1')
        result = self.repo.review('candidate-1', expected_revision=1, actor='reviewer', request_id='r')
        self.assertEqual(self.repo.review('candidate-1', expected_revision=1, actor='reviewer', request_id='r'), result)
        with self.assertRaises(AggregateConflict):
            self.repo.review('candidate-1', expected_revision=77, actor='reviewer', request_id='r')

    def test_competing_reviews_have_one_winner_and_one_audit_event(self):
        self.repo.create('candidate-1', {'content': 'synthetic claim'}, request_id='capture-1')
        barrier = threading.Barrier(2)
        def attempt(actor):
            barrier.wait(timeout=5)
            try:
                return self.repo.review('candidate-1', expected_revision=1, actor=actor, request_id='review-' + actor)
            except AggregateConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, ['alice', 'bob']))
        self.assertEqual(sum(result is not None for result in outcomes), 1)
        final = self.repo.get('candidate-1')
        self.assertEqual(final['status'], 'reviewed')
        self.assertEqual(len(final['audit']), 1)


class EvidenceKeyTests(unittest.TestCase):
    def setUp(self):
        self.backend = Fixture()
        self.repo = OpenSearchAggregate(self.backend, 'synthetic-ns', 'synthetic-ws')
        self.repo.initialize()
        self.material = hashlib.sha256(b'synthetic-aggregate-evidence-key').digest()

    def test_public_storage_identity_and_storage_credential_are_not_key_sources(self):
        with self.assertRaises(AggregateEvidenceKeyUnavailable):
            self.repo.require_commit_evidence_key()
        with self.assertRaises(AggregateEvidenceKeyUnavailable):
            self.repo.attest_commit_evidence({'x': 1})
        self.assertFalse(self.repo.verify_commit_evidence_attestation(
            {'x': 1, 'attestation': '0' * 64}))

        # Even a configured OpenSearch credential is not accepted as fallback.
        credentialed = Fixture()
        credentialed._authorization = 'Bearer synthetic-storage-credential'
        repo = OpenSearchAggregate(credentialed, 'synthetic-ns', 'synthetic-ws')
        repo.initialize()
        with self.assertRaises(AggregateEvidenceKeyUnavailable):
            repo.require_commit_evidence_key()

        keyed = OpenSearchAggregate(self.backend, 'synthetic-ns', 'synthetic-ws',
                                    evidence_key=self.material)
        payload = {'x': 1}
        attestation = keyed.attest_commit_evidence(payload)
        self.assertTrue(keyed.verify_commit_evidence_attestation(
            {**payload, 'attestation': attestation}))
        self.assertEqual(len(keyed.commit_evidence_key_id()), 64)

        # The pre-repair public-material key derivation is rejected.
        material = ['palimpsest-authority-ack-evidence-key-v1', 'synthetic-ns',
                    'synthetic-ws', 'aggregate-fixture', 'fixture-cluster', 'fixture-index']
        public_key = hashlib.sha256(json.dumps(
            material, ensure_ascii=True, separators=(',', ':')).encode('ascii')).digest()
        import hmac
        forged = hmac.new(public_key, json.dumps(
            ['palimpsest-authority-ack-evidence-v1', payload], sort_keys=True,
            ensure_ascii=True, separators=(',', ':')).encode('ascii'),
            hashlib.sha256).hexdigest()
        self.assertFalse(keyed.verify_commit_evidence_attestation(
            {**payload, 'attestation': forged}))

    def test_key_is_bound_to_scope_and_verified_storage_identity(self):
        keyed = OpenSearchAggregate(self.backend, 'synthetic-ns', 'synthetic-ws',
                                    evidence_key=self.material)
        payload = {'x': 1}
        proof = {**payload, 'attestation': keyed.attest_commit_evidence(payload)}
        self.assertTrue(keyed.verify_commit_evidence_attestation(proof))

        other_backend = Fixture()
        other_scope = OpenSearchAggregate(other_backend, 'other-ns', 'synthetic-ws',
                                          evidence_key=self.material)
        other_scope.initialize()
        self.assertFalse(other_scope.verify_commit_evidence_attestation(proof))

        other_index = Fixture()
        other_index.index = 'aggregate-other'
        other_repo = OpenSearchAggregate(other_index, 'synthetic-ns', 'synthetic-ws',
                                         evidence_key=self.material)
        other_repo.initialize()
        self.assertFalse(other_repo.verify_commit_evidence_attestation(proof))

    def test_invalid_key_configuration_and_file_permissions_fail_closed(self):
        for bad in (b'x' * (EVIDENCE_KEY_BYTES - 1), b'x' * (EVIDENCE_KEY_BYTES + 1),
                    'x' * EVIDENCE_KEY_BYTES, bytearray(EVIDENCE_KEY_BYTES)):
            with self.subTest(bad=type(bad).__name__ + str(len(bad))):
                with self.assertRaisesRegex(ValueError, '32 raw private bytes'):
                    OpenSearchAggregate(self.backend, 'synthetic-ns', 'synthetic-ws',
                                        evidence_key=bad)

        with tempfile.TemporaryDirectory() as root:
            key = os.path.join(root, 'evidence-key')
            with open(key, 'wb') as stream:
                stream.write(self.material)
            os.chmod(key, 0o600)
            self.assertEqual(load_evidence_key_file(key), self.material)

            def rejected(path):
                with self.assertRaises(ValueError) as caught:
                    load_evidence_key_file(path)
                self.assertNotIn(self.material.hex(), str(caught.exception))
                self.assertNotIn(key, str(caught.exception))

            os.chmod(key, 0o640)
            rejected(key)
            os.chmod(key, 0o600)
            wrong_length = os.path.join(root, 'short-key')
            with open(wrong_length, 'wb') as stream:
                stream.write(self.material[:-1])
            os.chmod(wrong_length, 0o600)
            rejected(wrong_length)
            link = os.path.join(root, 'key-link')
            os.symlink(key, link)
            rejected(link)
            hard = os.path.join(root, 'key-hard')
            os.link(key, hard)
            rejected(key)
            rejected(root)
            rejected(os.path.join(root, 'absent'))


if __name__ == '__main__':
    unittest.main()
