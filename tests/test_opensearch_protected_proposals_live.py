"""Isolated disposable OpenSearch tests for protected native decisions.

Opt in with ``PALIMPSEST_TEST_OPENSEARCH_PORT`` pointing at the dedicated
loopback node named ``palimpsest-authority-contract-test``.  Every test uses
unique indexes with a zero-replica template and removes them afterwards; no
configured or production index is read or mutated.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import create_authority_app
from adapters.opensearch_credential_integration import OpenSearchAuthorityCredentialAdapter
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_audit import OpenSearchAuditChain
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from tests.test_opensearch_authority import Embeddings

_PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")
_EVIDENCE_KEY = hashlib.sha256(
    b"synthetic-native-protected-evidence-key-fixture-only").digest()


class _NativeEnvironment:
    def __init__(self, *, evidence_key=_EVIDENCE_KEY):
        port = int(_PORT)
        self.base_url = f"http://127.0.0.1:{port}"
        self.namespace, self.workspace = "synthetic-live", "protected-live"
        self.prefix = "palimpsest-native-protected-" + uuid.uuid4().hex
        self.evidence_key = evidence_key
        self._cleanup = []

        def backend(suffix):
            index = self.prefix + "-" + suffix
            store = NativeOpenSearchVectorStore(self.base_url, index, 2)
            template = "/_index_template/" + index
            try:
                store._request("DELETE", template, root=True, allow_not_found=True)
            except Exception:
                pass
            assert store._request("PUT", template, {
                "index_patterns": [index],
                "template": {"settings": {"number_of_replicas": 0}},
            }, root=True).get("acknowledged") is True
            self._cleanup.append((store, template))
            return store

        self.authority_backend = backend("authority")
        self.authority = OpenSearchAuthority(
            self.authority_backend, Embeddings(), self.namespace, self.workspace)
        self.authority.initialize()
        self.candidate_backend = backend("candidates")
        self.aggregate = OpenSearchAggregate(
            self.candidate_backend, self.namespace, self.workspace,
            evidence_key=self.evidence_key)
        self.aggregate.initialize()
        self.candidates = OpenSearchCandidateService(self.aggregate)
        self.credential_backend = backend("credentials")
        self.registry = OpenSearchCredentialRegistry(
            self.credential_backend, self.namespace, self.workspace,
            protected_review=True)
        self.registry.initialize()
        self.audit_backend = backend("audit")
        self.audit = OpenSearchAuditChain(
            self.audit_backend, self.namespace, self.workspace)
        self.audit.initialize()
        self.records = {
            "proposer": self.registry.provision_protected(
                "proposer", self.namespace, self.workspace, "proposal_submit"),
            "reviewer": self.registry.provision_protected(
                "reviewer", self.namespace, self.workspace, "proposal_review"),
            "reviewer_two": self.registry.provision_protected(
                "reviewer-two", self.namespace, self.workspace, "proposal_review"),
            "receipt": self.registry.provision_protected(
                "receipt", self.namespace, self.workspace, "proposal_receipt"),
        }
        self.tokens = {name: record["token"] for name, record in self.records.items()}
        self.app = create_authority_app(
            self.authority, OpenSearchAuthorityCredentialAdapter(self.registry),
            candidate_service=self.candidates, audit_chain=self.audit,
            protected_review=True)
        self.client = TestClient(
            self.app, base_url="http://127.0.0.1:15321", client=("127.0.0.1", 12345))
        self.client.__enter__()

    def restart(self):
        """Attach fresh clients/services to the same already-initialized indexes."""
        fresh = object.__new__(type(self))
        fresh.base_url = self.base_url
        fresh.namespace, fresh.workspace = self.namespace, self.workspace
        fresh.prefix = self.prefix
        fresh.evidence_key = self.evidence_key
        fresh._cleanup = []
        backend = lambda suffix: NativeOpenSearchVectorStore(
            fresh.base_url, fresh.prefix + "-" + suffix, 2)
        fresh.authority_backend = backend("authority")
        fresh.authority = OpenSearchAuthority(
            fresh.authority_backend, Embeddings(), fresh.namespace, fresh.workspace)
        fresh.candidate_backend = backend("candidates")
        fresh.aggregate = OpenSearchAggregate(
            fresh.candidate_backend, fresh.namespace, fresh.workspace,
            evidence_key=fresh.evidence_key)
        fresh.candidates = OpenSearchCandidateService(fresh.aggregate)
        fresh.credential_backend = backend("credentials")
        fresh.registry = OpenSearchCredentialRegistry(
            fresh.credential_backend, fresh.namespace, fresh.workspace,
            protected_review=True)
        fresh.audit_backend = backend("audit")
        fresh.audit = OpenSearchAuditChain(
            fresh.audit_backend, fresh.namespace, fresh.workspace)
        fresh.tokens = dict(self.tokens)
        fresh.records = dict(self.records)
        fresh.app = create_authority_app(
            fresh.authority, OpenSearchAuthorityCredentialAdapter(fresh.registry),
            candidate_service=fresh.candidates, audit_chain=fresh.audit,
            protected_review=True)
        fresh.client = TestClient(
            fresh.app, base_url="http://127.0.0.1:15321", client=("127.0.0.1", 12345))
        fresh.client.__enter__()
        return fresh

    def close(self):
        try:
            self.client.__exit__(None, None, None)
        finally:
            for store, template in reversed(self._cleanup):
                try:
                    store._request("DELETE", "", allow_not_found=True)
                except Exception:
                    pass
                try:
                    store._request("DELETE", template, root=True, allow_not_found=True)
                except Exception:
                    pass

    def rpc(self, name, arguments, token):
        result = self.client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": name, "arguments": arguments}}).json()["result"]
        if not result.get("isError") and "structuredContent" not in result:
            result["structuredContent"] = json.loads(result["content"][0]["text"])
        return result

    def ok(self, name, arguments, role):
        result = self.rpc(name, arguments, self.tokens[role])
        assert not result.get("isError"), result
        return result["structuredContent"]

    def refused(self, name, arguments, role, code="conflict"):
        result = self.rpc(name, arguments, self.tokens[role])
        assert result.get("isError"), result
        text = result["content"][0]["text"]
        assert text == code or text.endswith(": " + code), (text, result)
        return result

    def submit(self, key, *, operation="add", **fields):
        arguments = {
            "operation": operation, "intent": f"Native live {key} intent.",
            "request_id": f"native-live-{key}-submit", **fields,
        }
        return self.ok("memory_proposal_submit", arguments, "proposer")

    def preview(self, proposal_id, decision="approve", role="reviewer"):
        return self.ok("memory_proposal_preview",
                       {"proposal_id": proposal_id, "decision": decision}, role)

    def decide_args(self, preview, key, *, decision="approve"):
        arguments = {
            "proposal_id": preview["proposal_id"], "decision": decision,
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_proposal_revision": preview["proposal_revision"],
            "request_id": f"native-live-{key}-decide",
            "confirmed_intent_sha256": preview["intent_sha256"],
            "confirmed_content_sha256": preview["content_sha256"],
        }
        if decision == "reject":
            arguments["confirmed_content_sha256"] = None
            arguments["reason"] = "Not approved in native live test."
        return arguments

    def claim(self, proposal_id):
        return self.aggregate.get("proposalclaim-" + proposal_id)

    def claim_version(self, proposal_id):
        return self.aggregate.get_versioned("proposalclaim-" + proposal_id)

    def authority_count(self):
        response = self.authority_backend._request(
            "POST", "/_search", {"size": 100, "query": {"match_all": {}}})
        return len(response["hits"]["hits"])

    def confirmed_events(self):
        return [event for event in self.audit.read()
                if event["operation"] == "proposal_decide"
                and event.get("outcome") == "confirmed"]


@unittest.skipUnless(_PORT, "requires the disposable loopback OpenSearch node")
class LiveNativeProtectedProposalTests(unittest.TestCase):
    def setUp(self):
        prop = _PORT or ""
        if not prop.isascii() or not prop.isdecimal() or not 1 <= int(prop) <= 65535:
            self.fail("PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port")
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.CRITICAL)
        self.sqlite = patch("sqlite3.connect",
                            side_effect=AssertionError("SQLite forbidden"))
        self.sqlite.start()
        self.addCleanup(self.sqlite.stop)

    def _env(self, **options):
        env = _NativeEnvironment(**options)
        self.addCleanup(env.close)
        root = env.authority_backend._request("GET", "/", root=True)
        self.assertEqual(root["version"]["distribution"], "opensearch")
        self.assertEqual(root["cluster_name"], "palimpsest-authority-contract-test")
        return env

    def _expires(self, preview):
        return datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))

    def test_live_native_in_window_approve_and_reject(self):
        env = self._env()
        for decision in ("approve", "reject"):
            with self.subTest(decision=decision):
                before = env.authority_count()
                prop = env.submit(
                    f"inwindow-{decision}",
                    content=f"Synthetic native live {decision} fact.",
                    source="hermes-builtin:memory", category="general")
                preview = env.preview(prop["proposal_id"], decision)
                args = env.decide_args(preview, f"inwindow-{decision}", decision=decision)
                result = env.rpc("memory_proposal_decide", args, env.tokens["reviewer"])
                self.assertFalse(result.get("isError"), result)
                payload = result["structuredContent"]
                self.assertEqual(payload["status"],
                                 "approved" if decision == "approve" else "rejected")
                expected = 1 if decision == "approve" else 0
                self.assertEqual(env.authority_count() - before, expected)
                claim, meta = env.claim_version(prop["proposal_id"])
                self.assertEqual(claim["revision"], 2)
                proof = claim["payload"]["commit_boundary_proof"]
                self.assertEqual(proof["version"], "palimpsest-authority-ack-evidence-v1")
                self.assertEqual(proof["claim_revision"], 1)
                self.assertLess(proof["committed_at"], preview["expires_at"])
                self.assertGreater(meta["seq_no"], proof["claim_seq_no"])
                self.assertTrue(env.aggregate.verify_commit_evidence_attestation(proof))
        self.assertEqual(len(env.confirmed_events()), 2)

    def test_live_native_expiry_pre_send_post_commit_equality_no_effect(self):
        env = self._env()
        cases = ("pre_send", "post_commit", "equality")
        for case in cases:
            with self.subTest(case=case):
                before = env.authority_count()
                prop = env.submit(
                    f"expiry-{case}",
                    content=f"Synthetic native expiry {case} fact.",
                    source="hermes-builtin:memory", category="general")
                preview = env.preview(prop["proposal_id"])
                args = env.decide_args(preview, f"expiry-{case}")
                expires = self._expires(preview)
                clock = {"now": expires - timedelta(seconds=10)}
                held, release = threading.Event(), threading.Event()
                original = env.candidate_backend._request

                def pause(method, path, body=None, **kw):
                    payload = body.get("payload") if isinstance(body, dict) else None
                    is_claim_create = (
                        method == "PUT" and str(path).startswith("/_create/")
                        and isinstance(payload, dict)
                        and payload.get("kind") == "memory_proposal_decision_claim")
                    if is_claim_create and case == "pre_send":
                        held.set()
                        self.assertTrue(release.wait(15), "pre-send pause timed out")
                        return original(method, path, body, **kw)
                    response = original(method, path, body, **kw)
                    if is_claim_create and case == "post_commit":
                        held.set()
                        self.assertTrue(release.wait(15), "post-commit pause timed out")
                    return response

                with patch.object(env.candidate_backend, "_request", side_effect=pause), \
                        patch("palimpsest.opensearch_proposal_review._utcnow",
                              side_effect=lambda: clock["now"]), \
                        ThreadPoolExecutor(max_workers=1) as pool:
                    if case == "equality":
                        clock["now"] = expires
                        result = env.rpc("memory_proposal_decide", args, env.tokens["reviewer"])
                    else:
                        pending = pool.submit(env.rpc, "memory_proposal_decide", args,
                                              env.tokens["reviewer"])
                        self.assertTrue(held.wait(10), "decision did not reach pause")
                        clock["now"] = expires + timedelta(seconds=1)
                        release.set()
                        result = pending.result(timeout=20)
                self.assertTrue(result.get("isError"), result)
                self.assertIn("conflict", result["content"][0]["text"])
                self.assertEqual(env.authority_count() - before, 0)
                try:
                    claim = env.claim(prop["proposal_id"])
                except Exception:
                    claim = None
                if claim is not None:
                    self.assertEqual(claim["revision"], 1)
                    self.assertNotIn("commit_boundary_proof", claim["payload"])
                self.assertEqual(env.aggregate.get(prop["proposal_id"])["status"], "pending")
                with patch("palimpsest.opensearch_proposal_review._utcnow",
                           return_value=expires + timedelta(minutes=1)):
                    env.refused("memory_proposal_decide", args, "reviewer", "conflict")
                self.assertEqual(env.authority_count() - before, 0)
        self.assertEqual(len(env.confirmed_events()), 0)

    def test_live_native_lost_claim_ack_no_effect_and_lost_seal_ack_recovery(self):
        env = self._env()
        before = env.authority_count()
        # Lost claim-create acknowledgement: provisional claim only, never a decision.
        prop = env.submit("lost-claim", content="Synthetic native lost claim fact.",
                          source="hermes-builtin:memory", category="general")
        preview = env.preview(prop["proposal_id"])
        args = env.decide_args(preview, "lost-claim")
        expires = self._expires(preview)
        original = env.candidate_backend._request
        lost = {"done": False}

        def lose_claim_ack(method, path, body=None, **kw):
            response = original(method, path, body, **kw)
            payload = body.get("payload") if isinstance(body, dict) else None
            if (not lost["done"] and method == "PUT" and str(path).startswith("/_create/")
                    and isinstance(payload, dict)
                    and payload.get("kind") == "memory_proposal_decision_claim"):
                lost["done"] = True
                raise RuntimeError("decision claim acknowledgement lost")
            return response

        with patch.object(env.candidate_backend, "_request", side_effect=lose_claim_ack):
            failed = env.rpc("memory_proposal_decide", args, env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertTrue(lost["done"])
        self.assertEqual(env.authority_count() - before, 0)
        claim = env.claim(prop["proposal_id"])
        self.assertEqual(claim["revision"], 1)
        self.assertNotIn("commit_boundary_proof", claim["payload"])
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(minutes=1)):
            env.refused("memory_proposal_decide", args, "reviewer", "conflict")
        self.assertEqual(env.authority_count() - before, 0)

        # Lost seal acknowledgement after the observed pre-expiry decision:
        # persisted sealed evidence recovers after expiry exactly once.
        sealed_prop = env.submit("lost-seal", content="Synthetic native lost seal fact.",
                                 source="hermes-builtin:memory", category="general")
        sealed_preview = env.preview(sealed_prop["proposal_id"])
        sealed_args = env.decide_args(sealed_preview, "lost-seal")
        sealed_expires = self._expires(sealed_preview)
        original_update = env.aggregate.update
        lost_seal = {"done": False}

        def lose_seal_ack(*a, **kw):
            response = original_update(*a, **kw)
            if (not lost_seal["done"]
                    and str(kw.get("request_id", "")).startswith("proposal-claim-proof:")):
                lost_seal["done"] = True
                raise RuntimeError("seal acknowledgement lost")
            return response

        with patch.object(env.aggregate, "update", side_effect=lose_seal_ack):
            failed = env.rpc("memory_proposal_decide", sealed_args, env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertTrue(lost_seal["done"])
        self.assertEqual(env.authority_count() - before, 0)
        sealed = env.claim(sealed_prop["proposal_id"])
        self.assertEqual(sealed["revision"], 2)
        self.assertTrue(sealed["payload"]["commit_boundary_proof"])
        fresh = env.restart()
        self.addCleanup(fresh.close)
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=sealed_expires + timedelta(minutes=1)):
            recovered = fresh.rpc("memory_proposal_decide", sealed_args,
                                  fresh.tokens["reviewer"])
        self.assertFalse(recovered.get("isError"), recovered)
        self.assertEqual(recovered["structuredContent"]["status"], "approved")
        self.assertEqual(fresh.authority_count() - before, 1)
        self.assertEqual(len(fresh.confirmed_events()), 1)

    def test_live_native_missing_key_reports_unavailable_without_effect(self):
        env = self._env(evidence_key=None)
        before_authority = env.authority_count()
        self.assertIsNone(getattr(env.candidate_backend, "_authorization", None))
        prop = env.submit("missing-key", content="Synthetic native missing key fact.",
                          source="hermes-builtin:memory", category="general")
        refused = env.rpc("memory_proposal_preview",
                          {"proposal_id": prop["proposal_id"], "decision": "approve"},
                          env.tokens["reviewer"])
        self.assertTrue(refused.get("isError"), refused)
        self.assertTrue(refused["content"][0]["text"].endswith(
            "protected_review_unavailable"), refused)
        self.assertEqual(env.authority_count(), before_authority)
        try:
            env.claim(prop["proposal_id"])
            claimed = True
        except Exception:
            claimed = False
        self.assertFalse(claimed)
        self.assertEqual(env.aggregate.get(prop["proposal_id"])["status"], "pending")

    def test_live_native_wrong_key_refuses_and_provisioned_key_recovers_after_expiry(self):
        env = self._env()
        self.assertIsNone(getattr(env.candidate_backend, "_authorization", None))
        before = env.authority_count()
        prop = env.submit("wrong-key-recovery", content="Synthetic native wrong key fact.",
                          source="hermes-builtin:memory", category="general")
        preview = env.preview(prop["proposal_id"])
        args = env.decide_args(preview, "wrong-key-recovery")
        expires = self._expires(preview)
        original_update = env.aggregate.update
        lost_seal = {"done": False}

        def lose_seal_ack(*a, **kw):
            response = original_update(*a, **kw)
            if (not lost_seal["done"]
                    and str(kw.get("request_id", "")).startswith("proposal-claim-proof:")):
                lost_seal["done"] = True
                raise RuntimeError("seal acknowledgement lost")
            return response

        with patch.object(env.aggregate, "update", side_effect=lose_seal_ack):
            failed = env.rpc("memory_proposal_decide", args, env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertTrue(lost_seal["done"])
        self.assertEqual(env.authority_count() - before, 0)
        sealed = env.claim(prop["proposal_id"])
        self.assertEqual(sealed["revision"], 2)
        proof = sealed["payload"]["commit_boundary_proof"]
        self.assertEqual(len(proof["evidence_key_id"]), 64)
        self.assertTrue(env.aggregate.verify_commit_evidence_attestation(proof))

        fresh = env.restart()
        self.addCleanup(fresh.close)
        fresh.aggregate._evidence_secret = hashlib.sha256(
            b"synthetic-native-wrong-recovery-key").digest()
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(minutes=1)):
            wrong = fresh.rpc("memory_proposal_decide", args, fresh.tokens["reviewer"])
        self.assertTrue(wrong.get("isError"), wrong)
        self.assertTrue(wrong["content"][0]["text"].endswith(
            "protected_review_unavailable"), wrong)
        self.assertEqual(fresh.authority_count() - before, 0)
        fresh.aggregate._evidence_secret = fresh.evidence_key
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(minutes=1)):
            recovered = fresh.rpc("memory_proposal_decide", args, fresh.tokens["reviewer"])
        self.assertFalse(recovered.get("isError"), recovered)
        self.assertEqual(recovered["structuredContent"]["status"], "approved")
        self.assertEqual(fresh.authority_count() - before, 1)
        self.assertEqual(len(fresh.confirmed_events()), 1)

    def test_live_native_provisional_claim_without_proof_fails_closed(self):
        env = self._env()
        before = env.authority_count()
        prop = env.submit("provisional", content="Synthetic native provisional fact.",
                          source="hermes-builtin:memory", category="general")
        preview = env.preview(prop["proposal_id"])
        args = env.decide_args(preview, "provisional")
        expires = self._expires(preview)
        original_update = env.aggregate.update

        def crash_before_seal(*a, **kw):
            if str(kw.get("request_id", "")).startswith("proposal-claim-proof:"):
                raise RuntimeError("simulated crash before seal")
            return original_update(*a, **kw)

        with patch.object(env.aggregate, "update", side_effect=crash_before_seal):
            failed = env.rpc("memory_proposal_decide", args, env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertEqual(env.authority_count() - before, 0)
        claim = env.claim(prop["proposal_id"])
        self.assertEqual(claim["revision"], 1)
        self.assertNotIn("commit_boundary_proof", claim["payload"])
        env.refused("memory_proposal_decide", args, "reviewer", "conflict")
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(minutes=1)):
            env.refused("memory_proposal_decide", args, "reviewer", "conflict")
        self.assertEqual(env.authority_count() - before, 0)
        self.assertEqual(len(env.confirmed_events()), 0)


if __name__ == "__main__":
    unittest.main()
