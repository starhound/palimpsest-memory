"""Opt-in real OpenSearch checks for scoped append-only audit chains."""
from __future__ import annotations

import os
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_audit import _RESOURCE, OpenSearchAuditChain

PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")
CLUSTER = "palimpsest-authority-contract-test"


@unittest.skipUnless(PORT, "requires disposable loopback OpenSearch")
class LiveOpenSearchAuditTests(unittest.TestCase):
    def setUp(self):
        if PORT != "19273":
            self.fail("PALIMPSEST_TEST_OPENSEARCH_PORT must be exactly 19273")
        self.backend, self.chain = self.new_chain("synthetic-audit-ns", "synthetic-audit-ws")

    def new_chain(self, namespace: str, workspace: str):
        index = "palimpsest-audit-contract-" + uuid.uuid4().hex
        backend = NativeOpenSearchVectorStore(f"http://127.0.0.1:{int(PORT)}", index, 2)
        root = backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], CLUSTER)
        self.assertEqual(root["version"]["distribution"], "opensearch")
        template = "/_index_template/" + index
        self.addCleanup(backend._request, "DELETE", template, root=True, allow_not_found=True)
        result = backend._request("PUT", template, {
            "index_patterns": [index],
            "template": {"settings": {"number_of_replicas": 0}},
        }, root=True)
        self.assertIs(result.get("acknowledged"), True)
        self.addCleanup(backend._request, "DELETE", "", allow_not_found=True)
        chain = OpenSearchAuditChain(backend, namespace, workspace)
        chain.initialize()
        return backend, chain

    @staticmethod
    def event(request_id: str, *, workspace_resource: str = "synthetic-resource"):
        return {
            "request_id": request_id,
            "principal": "synthetic-operator",
            "operation": "test-append",
            "resource": workspace_resource,
            "outcome": "ok",
            "details": {"content_sha256": "a" * 64, "item_count": 1},
        }

    @staticmethod
    def signing_keys():
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        private_key = Ed25519PrivateKey.generate()
        private = private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        public = private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        return private, public

    def test_scoped_concurrent_appends_and_real_signed_checkpoint(self):
        _, other_scope = self.new_chain("synthetic-audit-ns", "different-workspace")
        self.assertEqual(other_scope.read(), [])

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: self.chain.append(self.event(f"parallel-{i}")), range(24)))
        self.assertEqual(sorted(result["sequence"] for result in results), list(range(1, 25)))
        events = self.chain.read()
        self.assertEqual([event["sequence"] for event in events], list(range(1, 25)))
        self.assertTrue(self.chain.verify()["valid"])
        self.assertEqual(other_scope.read(), [])

        private, public = self.signing_keys()
        checkpoint = self.chain.checkpoint(private)
        report = self.chain.verify(checkpoint, public)
        self.assertTrue(report["valid"])
        self.assertTrue(report["anchored"])
        self.assertEqual(report["anchored_event_count"], 24)

        _, foreign_scope = self.new_chain("synthetic-audit-ns", "foreign-workspace")
        self.assertFalse(foreign_scope.verify(checkpoint, public)["valid"])
        self.assertFalse(self.chain.verify(checkpoint, b"not the trusted public key")["valid"])

    def test_signed_checkpoint_rejects_live_chain_rollback(self):
        private, public = self.signing_keys()
        self.chain.append(self.event("before-rollback-1"))
        self.chain.append(self.event("before-rollback-2"))
        checkpoint_two = self.chain.checkpoint(private)
        self.chain.append(self.event("before-rollback-3"))
        checkpoint_three = self.chain.checkpoint(private)
        self.chain.append(self.event("after-checkpoint"))
        self.assertEqual(self.chain.verify(checkpoint_two, public)["anchored_event_count"], 2)
        self.assertEqual(self.chain.verify(checkpoint_three, public)["anchored_event_count"], 3)

        aggregate = self.chain.repository._read(_RESOURCE)
        self.assertIsNotNone(aggregate)
        rolled_back = dict(aggregate["_source"])
        rolled_back["payload"] = {
            "kind": "audit_chain",
            "events": rolled_back["payload"]["events"][:2],
        }
        ident = aggregate["_id"]
        response = self.backend._request(
            "PUT", f"/_doc/{ident}?refresh=wait_for&if_seq_no={aggregate['_seq_no']}"
            f"&if_primary_term={aggregate['_primary_term']}", rolled_back,
        )
        self.assertEqual(response.get("result"), "updated")
        report = self.chain.verify(checkpoint_three, public)
        self.assertFalse(report["valid"])
        self.assertEqual(report["reason"], "checkpoint identity, signature, or prefix mismatch")


if __name__ == "__main__":
    unittest.main()
