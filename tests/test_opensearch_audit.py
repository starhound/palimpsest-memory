import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from palimpsest.opensearch_aggregate import AggregateConflict
from palimpsest.opensearch_audit import OpenSearchAuditChain
from tests.test_opensearch_aggregate import Fixture


class OpenSearchAuditTests(unittest.TestCase):
    def setUp(self):
        self.backend = Fixture()
        self.chain = OpenSearchAuditChain(self.backend, 'ns-a', 'ws-a')
        self.chain.initialize()

    def event(self, rid='r1', resource='opaque-id'):
        return dict(request_id=rid, principal='operator', operation='correct',
                    resource=resource, outcome='ok', details={'content_sha256': 'a' * 64})

    def test_append_read_verify_scope_and_content_free(self):
        one = self.chain.append(self.event())
        self.assertEqual(one['sequence'], 1)
        self.assertEqual(self.chain.append(self.event()), one)
        self.assertTrue(self.chain.verify()['valid'])
        self.assertEqual(len(self.chain.read()), 1)
        self.assertNotIn('secret user text', str(self.backend.docs))
        other = OpenSearchAuditChain(Fixture(), 'ns-a', 'ws-b')
        other.initialize()
        self.assertEqual(other.read(), [])
        with self.assertRaises(AggregateConflict):
            self.chain.append(self.event(resource='other-id'))

    def test_verification_and_append_do_not_treat_invalid_identity_as_empty_chain(self):
        self.assertEqual(self.chain.verify()['event_count'], 0)
        self.chain.append(self.event())
        with patch.object(self.chain.repository, '_check_mapping', side_effect=ValueError('invalid index mapping')), \
                patch.object(self.backend, '_request', wraps=self.backend._request) as calls:
            for operation in (self.chain.verify, lambda: self.chain.append(self.event('r2'))):
                with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, 'invalid index mapping'):
                    operation()
            self.assertTrue(all(call.args[0] == 'GET' for call in calls.call_args_list))
        self.assertEqual(self.chain.verify()['event_count'], 1)

    def test_verification_does_not_accept_contradictory_audit_document_miss(self):
        self.chain.append(self.event())
        request = self.backend._request

        def malformed(method, path, body=None, **kwargs):
            result = request(method, path, body, **kwargs)
            if method == 'GET' and path.startswith('/_doc/'):
                return {**result, 'found': False}
            return result

        with patch.object(self.backend, '_request', side_effect=malformed):
            with self.assertRaisesRegex(RuntimeError, 'invalid scoped aggregate readback'):
                self.chain.verify()

    def test_concurrent_append_is_sequential_and_tampering_detected(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda i: self.chain.append(self.event(f'r{i}')), range(18)))
        report = self.chain.verify()
        self.assertTrue(report['valid'])
        self.assertEqual(report['event_count'], 18)
        doc = next(iter(self.backend.docs.values()))['_source']
        doc['payload']['events'][4]['outcome'] = 'forged'
        self.assertFalse(self.chain.verify()['valid'])

    def test_signed_checkpoint_anchors_prefix_and_rejects_wrong_scope(self):
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PrivateKey,
            )
        except ImportError:
            self.skipTest('cryptography optional')
        key = Ed25519PrivateKey.generate()
        private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.chain.append(self.event())
        checkpoint = self.chain.checkpoint(private)
        self.chain.append(self.event('r2'))
        self.assertTrue(self.chain.verify(checkpoint, public)['anchored'])
        foreign = OpenSearchAuditChain(Fixture(), 'ns-b', 'ws-a')
        foreign.initialize()
        self.assertFalse(foreign.verify(checkpoint, public)['valid'])


if __name__ == '__main__':
    unittest.main()
