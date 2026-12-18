"""Protected candidate promotion interruption and recovery tests (offline).

Covers a sealed pre-expiry candidate decision claim, interruption before and
after the single authority apply, exact-once recovery from a fresh process
after preview expiry without minting a new decision, read-only receipt effect
semantics, missing-target ambiguity (forgotten/superseded/removed), expiry
TOCTOU refusal and revocation ordering.  Synthetic in-memory fixtures only.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from palimpsest import opensearch_protected_review as review_module

from tests.test_opensearch_protected_proposals import (
    ProposalEnvironment, _FixtureServer,
)


class CandidatePromotionRecoveryTests(unittest.TestCase):
    """Contract tests using the protected proposal fixture (candidate tools)."""

    def setUp(self):
        self.env = ProposalEnvironment()
        self.client = self.enterContext(TestClient(
            self.env.app, base_url="http://127.0.0.1:15311", client=("127.0.0.1", 12345)))

    def rpc(self, name, arguments, token):
        result = self.client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": name, "arguments": arguments}}).json()["result"]
        if not result.get("isError") and "structuredContent" not in result:
            result["structuredContent"] = json.loads(result["content"][0]["text"])
        return result

    def ok(self, name, arguments, token):
        result = self.rpc(name, arguments, token)
        self.assertFalse(result.get("isError"), result)
        return result["structuredContent"]

    def refused(self, name, arguments, token, code=None):
        result = self.rpc(name, arguments, token)
        self.assertTrue(result.get("isError"), result)
        text = result["content"][0]["text"]
        if code is not None:
            self.assertTrue(text == code or text.endswith(": " + code), (text, code, result))
        return text

    def capture_preview(self, *, content="Candidate recovery synthetic fact.",
                        request_id="candidate-recovery-capture", approve_request="candidate-recovery-approve"):
        captured = self.ok("candidate_capture", {
            "turn_id": "candidate-recovery-turn:" + request_id,
            "content": "synthetic source",
            "facts": [content], "request_id": request_id,
        }, self.env.tokens["proposer"])["candidates"][0]
        preview = self.ok("candidate_review_preview", {
            "candidate_id": captured["id"], "operation": "candidate_review_approve",
        }, self.env.tokens["reviewer"])
        args = {
            "candidate_id": captured["id"],
            "confirmed_content_sha256": captured["confirmation_sha256"],
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_revision": preview["revision"],
            "request_id": approve_request,
        }
        return captured, preview, args

    def expiry_after(self, preview, delta=timedelta(seconds=1)):
        return datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00")) + delta

    def candidate_row(self, candidate_id):
        return self.env.aggregate.get(candidate_id)

    def test_never_dispatched_pre_boundary_recovers_after_expiry_exactly_once(self):
        captured, preview, args = self.capture_preview()
        expected_memory_id = self.env.authority.request_ident(
            "candidate-promotion:" + captured["id"])
        original_update = self.env.aggregate.update

        def interrupt_before_dispatch(*call_args, **call_kwargs):
            if str(call_kwargs.get("request_id", "")).startswith(
                    "candidate-promotion-effect-dispatch:"):
                raise RuntimeError("injected before durable pre-dispatch boundary")
            return original_update(*call_args, **call_kwargs)

        with patch.object(self.env.aggregate, "update", side_effect=interrupt_before_dispatch):
            first = self.rpc("candidate_review_approve", args, self.env.tokens["reviewer"])
        self.assertTrue(first.get("isError"))
        row = self.candidate_row(captured["id"])
        self.assertEqual((row["status"], row["payload"]["decision"]), ("reviewed", "approved"))
        self.assertEqual(self.env.authority_backend.documents, {})
        # The durable decision claim and reserved effect exist; dispatch has
        # provably not been crossed, so work remains eligible for first apply.
        claim = self.env.aggregate.get("review-claim-" + captured["id"])
        self.assertEqual(claim["revision"], 2)
        self.assertIn("commit_boundary_proof", claim["payload"])
        self.assertLessEqual(claim["payload"]["decision_committed_at"],
                             preview["expires_at"])
        effect = self.env.aggregate.get("review-effect-" + captured["id"])
        self.assertEqual(effect["payload"]["state"], "reserved")
        gate_epoch = self.env.registry._find_principal(
            self.env.records["reviewer"]["principal_id"])["_source"]["protected_review_gate"]["epoch"]
        self.assertEqual(gate_epoch, 1)
        after_interrupt = self.env.report()

        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview, timedelta(days=1))):
            # Read-only receipt must not claim an authority effect and must not mutate.
            lookup = self.ok("candidate_decision_receipt", {
                "candidate_id": captured["id"], "request_id": args["request_id"],
            }, self.env.tokens["receipt"])
            self.assertTrue(lookup["committed"] and lookup["decision_committed"])
            self.assertTrue(lookup["read_only"])
            self.assertIsNone(lookup["receipt"]["memory_id"])
            self.assertEqual(lookup["receipt"]["expected_memory_id"], expected_memory_id)
            self.assertFalse(lookup["authority_effect"]["confirmed"])
            self.assertEqual(lookup["authority_effect"]["state"], "reserved_not_applied")
            self.assertEqual(lookup["authority_effect"]["provenance"], "reserved")
            self.assertEqual(self.env.report(), after_interrupt)

            # A fresh request id cannot mint a new decision or recovery after expiry.
            self.refused("candidate_review_approve", {**args, "request_id": "candidate-new-decision"},
                         self.env.tokens["reviewer"], "conflict")
            self.assertEqual(self.env.report(), after_interrupt)

            recovered = self.ok("candidate_recover", args, self.env.tokens["reviewer"])
        self.assertEqual(recovered["status"], "approved")
        self.assertEqual(recovered["authority_status"], "active")
        self.assertEqual(recovered["authority_memory_id"], expected_memory_id)
        self.assertEqual(recovered["authority_revision"], 1)
        self.assertTrue(recovered["authority_promoted"])
        self.assertTrue(recovered["replayed"])
        self.assertEqual(recovered["decision_gate_epoch"], 1)
        self.assertEqual(len(self.env.authority_backend.documents), 1)
        self.assertEqual(self.env.authority.inspect(expected_memory_id)["content"],
                         "Candidate recovery synthetic fact.")
        final_row = self.candidate_row(captured["id"])
        self.assertEqual((final_row["status"], len(final_row["audit"])), ("reviewed", 1))
        self.assertEqual(final_row["audit"][0]["request_id"], args["request_id"])
        gate_after = self.env.registry._find_principal(
            self.env.records["reviewer"]["principal_id"])["_source"]["protected_review_gate"]["epoch"]
        self.assertEqual(gate_after, 1)  # recovery minted no new credential decision
        effect_after = self.env.aggregate.get("review-effect-" + captured["id"])
        self.assertEqual(effect_after["payload"]["state"], "applied_observed")
        self.assertEqual(effect_after["payload"]["observed_revision"], 1)
        committed = self.env.report()

        # Exact retries now reconcile without any second effect or write.
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview, timedelta(days=1))):
            replay = self.ok("candidate_review_approve", args, self.env.tokens["reviewer"])
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["authority_memory_id"], expected_memory_id)
            lookup = self.ok("candidate_decision_receipt", {
                "candidate_id": captured["id"], "request_id": args["request_id"],
            }, self.env.tokens["receipt"])
        self.assertEqual(self.env.report(), committed)
        self.assertTrue(lookup["committed"])
        self.assertTrue(lookup["authority_effect"]["confirmed"])
        self.assertEqual(lookup["authority_effect"]["state"], "active_revision_1")
        self.assertEqual(lookup["authority_effect"]["provenance"], "applied_observed")
        self.assertEqual(lookup["receipt"]["memory_id"], expected_memory_id)
        self.assertEqual(self.env.report(), committed)

    def test_interruption_after_authority_apply_recovers_without_second_effect(self):
        captured, preview, args = self.capture_preview(
            content="Candidate after-apply synthetic fact.",
            request_id="candidate-after-capture", approve_request="candidate-after-approve")
        expected_memory_id = self.env.authority.request_ident(
            "candidate-promotion:" + captured["id"])
        original = self.env.authority.remember
        calls = []

        def lost_response(*call_args, **call_kwargs):
            result = original(*call_args, **call_kwargs)
            calls.append(result["id"])
            raise RuntimeError("response lost after authority commit")

        with patch.object(self.env.authority, "remember", side_effect=lost_response):
            first = self.rpc("candidate_review_approve", args, self.env.tokens["reviewer"])
        self.assertTrue(first.get("isError"))
        self.assertEqual(calls, [expected_memory_id])
        row = self.candidate_row(captured["id"])
        self.assertEqual((row["status"], row["payload"]["decision"]), ("reviewed", "approved"))
        self.assertEqual(len(self.env.authority_backend.documents), 1)
        self.assertEqual(self.env.authority.inspect(expected_memory_id)["content"],
                         "Candidate after-apply synthetic fact.")
        effect = self.env.aggregate.get("review-effect-" + captured["id"])
        self.assertEqual(effect["payload"]["state"], "applied_observed")
        applied_report = self.env.report()

        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview, timedelta(days=1))):
            # Receipt reports the verified authority effect read-only.
            lookup = self.ok("candidate_decision_receipt", {
                "candidate_id": captured["id"], "request_id": args["request_id"],
            }, self.env.tokens["receipt"])
            self.assertTrue(lookup["authority_effect"]["confirmed"])
            self.assertEqual(lookup["authority_effect"]["state"], "active_revision_1")
            self.assertEqual(self.env.report(), applied_report)
            with patch.object(self.env.authority, "remember",
                              side_effect=AssertionError("recovery must not replay remember")):
                recovered = self.ok("candidate_recover", args, self.env.tokens["reviewer"])
        self.assertEqual(recovered["authority_memory_id"], expected_memory_id)
        self.assertEqual(recovered["authority_status"], "active")
        self.assertTrue(recovered["replayed"])
        self.assertEqual(recovered["decision_gate_epoch"], 1)
        self.assertEqual(len(self.env.authority_backend.documents), 1)
        self.assertEqual(self.candidate_row(captured["id"])["payload"]["decision"], "approved")
        final_row = self.candidate_row(captured["id"])
        self.assertEqual(len(final_row["audit"]), 1)

    def test_recovery_never_recreates_or_overwrites_forgotten_superseded_or_removed_memory(self):
        # Applied, then independently forgotten -> conflict, no recreation, receipt distinguishes.
        captured, preview, args = self.capture_preview(
            content="Candidate forgotten synthetic fact.",
            request_id="candidate-forgotten-capture", approve_request="candidate-forgotten-approve")
        approved = self.ok("candidate_review_approve", args, self.env.tokens["reviewer"])
        memory_id = approved["authority_memory_id"]
        self.env.authority.forget(memory_id, 1)
        tombstone = self.env.report()
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview, timedelta(days=1))):
            self.refused("candidate_recover", args, self.env.tokens["reviewer"], "conflict")
            lookup = self.ok("candidate_decision_receipt", {
                "candidate_id": captured["id"], "request_id": args["request_id"],
            }, self.env.tokens["receipt"])
            self.assertEqual(self.env.report(), tombstone)
        self.assertFalse(lookup["authority_effect"]["confirmed"])
        self.assertEqual(lookup["authority_effect"]["state"], "forgotten")
        self.assertIsNone(lookup["receipt"]["memory_id"])
        self.assertEqual(lookup["receipt"]["expected_memory_id"], memory_id)
        with self.assertRaises(ValueError):
            self.env.authority.inspect(memory_id)
        self.assertEqual(self.env.authority.search("Candidate forgotten", 5), [])
        self.assertEqual(len(self.env.authority_backend.documents), 1)

        # Applied, then corrected/superseded -> conflict, newer revision untouched.
        captured2, preview2, args2 = self.capture_preview(
            content="Candidate superseded synthetic fact.",
            request_id="candidate-superseded-capture", approve_request="candidate-superseded-approve")
        approved2 = self.ok("candidate_review_approve", args2, self.env.tokens["reviewer"])
        memory2 = approved2["authority_memory_id"]
        corrected = self.env.authority.correct(memory2, "Candidate corrected newer revision.",
                                                "user-correction", 1)
        self.assertEqual(corrected["revision"], 2)
        superseded = self.env.report()
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview2, timedelta(days=1))):
            self.refused("candidate_recover", args2, self.env.tokens["reviewer"], "conflict")
            lookup2 = self.ok("candidate_decision_receipt", {
                "candidate_id": captured2["id"], "request_id": args2["request_id"],
            }, self.env.tokens["receipt"])
            self.assertEqual(self.env.report(), superseded)
        self.assertFalse(lookup2["authority_effect"]["confirmed"])
        self.assertEqual(lookup2["authority_effect"]["state"], "superseded")
        self.assertEqual(lookup2["authority_effect"]["observed_revision"], 2)
        inspected = self.env.authority.inspect(memory2)
        self.assertEqual((inspected["revision"], inspected["content"]), (2, "Candidate corrected newer revision."))

        # Applied, then physically removed from the target store -> durable effect
        # provenance reports unconfirmed and never blindly reapplies remember().
        captured3, preview3, args3 = self.capture_preview(
            content="Candidate removed synthetic fact.",
            request_id="candidate-removed-capture", approve_request="candidate-removed-approve")
        approved3 = self.ok("candidate_review_approve", args3, self.env.tokens["reviewer"])
        memory3 = approved3["authority_memory_id"]
        self.assertIn(memory3, self.env.authority_backend.documents)
        popped = self.env.authority_backend.documents.pop(memory3)
        self.assertEqual(self.env.authority_backend.documents.get(memory3), None)
        self.assertEqual(self.env.aggregate.get("review-effect-" + captured3["id"])["payload"]["state"],
                         "applied_observed")
        removed = self.env.report()
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview3, timedelta(days=1))):
            with patch.object(self.env.authority, "remember",
                              side_effect=AssertionError("must not recreate removed memory")):
                self.refused("candidate_recover", args3, self.env.tokens["reviewer"], "conflict")
            lookup3 = self.ok("candidate_decision_receipt", {
                "candidate_id": captured3["id"], "request_id": args3["request_id"],
            }, self.env.tokens["receipt"])
            self.assertEqual(self.env.report(), removed)
        self.assertFalse(lookup3["authority_effect"]["confirmed"])
        self.assertEqual(lookup3["authority_effect"]["state"], "unconfirmed")
        self.assertEqual(lookup3["authority_effect"]["provenance"], "applied_observed")
        self.assertNotIn(memory3, self.env.authority_backend.documents)
        self.env.authority_backend.documents[memory3] = popped  # restore fixture for cleanup sanity

    def test_dispatch_boundary_with_absent_target_stays_unconfirmed_without_recreation(self):
        captured, preview, args = self.capture_preview(
            content="Candidate dispatched missing target synthetic fact.",
            request_id="candidate-dispatched-capture",
            approve_request="candidate-dispatched-approve")
        expected_memory_id = self.env.authority.request_ident(
            "candidate-promotion:" + captured["id"])
        with patch.object(self.env.authority, "remember",
                          side_effect=RuntimeError("injected after durable dispatch boundary")):
            first = self.rpc("candidate_review_approve", args, self.env.tokens["reviewer"])
        self.assertTrue(first.get("isError"))
        effect = self.env.aggregate.get("review-effect-" + captured["id"])
        self.assertEqual(effect["payload"]["state"], "dispatched")
        self.assertEqual(self.env.authority_backend.documents, {})
        interrupted = self.env.report()
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview, timedelta(days=1))):
            lookup = self.ok("candidate_decision_receipt", {
                "candidate_id": captured["id"], "request_id": args["request_id"],
            }, self.env.tokens["receipt"])
            self.assertEqual(self.env.report(), interrupted)
            with patch.object(self.env.authority, "remember",
                              side_effect=AssertionError("must not redispatch after boundary")):
                self.refused("candidate_recover", args, self.env.tokens["reviewer"], "conflict")
                self.refused("candidate_recover", args, self.env.tokens["reviewer"], "conflict")
            self.assertEqual(self.env.report(), interrupted)
        self.assertFalse(lookup["authority_effect"]["confirmed"])
        self.assertEqual(lookup["authority_effect"]["state"], "unconfirmed")
        self.assertEqual(lookup["authority_effect"]["provenance"], "dispatched")
        self.assertIsNone(lookup["receipt"]["memory_id"])
        self.assertEqual(lookup["receipt"]["expected_memory_id"], expected_memory_id)
        self.assertNotIn(expected_memory_id, self.env.authority_backend.documents)

    def test_applied_then_removed_before_provenance_observation_never_recreated(self):
        captured, preview, args = self.capture_preview(
            content="Candidate applied removed before observed synthetic fact.",
            request_id="candidate-removed-before-provenance-capture",
            approve_request="candidate-removed-before-provenance-approve")
        expected_memory_id = self.env.authority.request_ident(
            "candidate-promotion:" + captured["id"])
        original = self.env.authority.remember
        removed = {}

        def apply_then_remove_then_interrupt(*call_args, **call_kwargs):
            result = original(*call_args, **call_kwargs)
            self.assertEqual(result["id"], expected_memory_id)
            self.assertIn(expected_memory_id, self.env.authority_backend.documents)
            removed["document"] = self.env.authority_backend.documents.pop(expected_memory_id)
            raise RuntimeError("injected interruption after apply and physical removal")

        with patch.object(self.env.authority, "remember",
                          side_effect=apply_then_remove_then_interrupt):
            first = self.rpc("candidate_review_approve", args, self.env.tokens["reviewer"])
        self.assertTrue(first.get("isError"))
        effect = self.env.aggregate.get("review-effect-" + captured["id"])
        self.assertEqual(effect["payload"]["state"], "dispatched")
        self.assertNotIn(expected_memory_id, self.env.authority_backend.documents)
        interrupted = self.env.report()

        authority_writes = []
        original_request = self.env.authority_backend._request

        def trace_writes(method, path, body=None, **kwargs):
            if method in ("PUT", "POST", "DELETE") and str(path).startswith(("/_doc/", "/_create/")):
                authority_writes.append((method, path))
            return original_request(method, path, body, **kwargs)

        with patch.object(self.env.authority_backend, "_request", side_effect=trace_writes), \
                patch("palimpsest.opensearch_protected_review._utcnow",
                      return_value=self.expiry_after(preview, timedelta(days=1))):
            lookup = self.ok("candidate_decision_receipt", {
                "candidate_id": captured["id"], "request_id": args["request_id"],
            }, self.env.tokens["receipt"])
            self.assertEqual(self.env.report(), interrupted)
            with patch.object(self.env.authority, "remember",
                              side_effect=AssertionError("ambiguous removed target was blindly recreated")):
                self.refused("candidate_recover", args, self.env.tokens["reviewer"], "conflict")
                self.refused("candidate_review_approve", args, self.env.tokens["reviewer"], "conflict")
            self.assertEqual(self.env.report(), interrupted)
        self.assertEqual(authority_writes, [])
        self.assertFalse(lookup["authority_effect"]["confirmed"])
        self.assertEqual(lookup["authority_effect"]["state"], "unconfirmed")
        self.assertEqual(lookup["authority_effect"]["provenance"], "dispatched")
        self.assertIsNone(lookup["receipt"]["memory_id"])
        self.assertEqual(lookup["receipt"]["expected_memory_id"], expected_memory_id)
        self.assertNotIn(expected_memory_id, self.env.authority_backend.documents)
        self.env.authority_backend.documents[expected_memory_id] = removed["document"]

    def test_expired_fresh_and_paused_claim_commit_fail_closed_without_effects(self):
        # Plain expired fresh decision: conflict before claim/effect.
        captured, preview, args = self.capture_preview(
            content="Candidate expired fresh synthetic fact.",
            request_id="candidate-expired-capture", approve_request="candidate-expired-approve")
        before = self.env.report()
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview, timedelta(days=1))):
            self.refused("candidate_review_approve", args, self.env.tokens["reviewer"], "conflict")
        self.assertEqual(self.env.report(), before)
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(self.candidate_row(captured["id"])["status"], "pending")

        # Pause the durable decision claim create until after preview expiry; the
        # authority-observed acknowledgement boundary must refuse and apply nothing.
        captured2, preview2, args2 = self.capture_preview(
            content="Candidate paused claim synthetic fact.",
            request_id="candidate-paused-capture", approve_request="candidate-paused-approve")
        response = self.env.registry._find_principal(
            self.env.records["reviewer"]["principal_id"])
        self.assertIsNotNone(response)
        aggregate = self.env.aggregate
        original_create = aggregate.create
        held, release = threading.Event(), threading.Event()
        stage_request = "stage-" + captured2["id"]

        def pause(resource_id, *call_args, **call_kwargs):
            if (resource_id.startswith("review-claim-")
                    or call_kwargs.get("request_id") == stage_request):
                held.set()
                if not release.wait(15):
                    raise RuntimeError("timeout")
            return original_create(resource_id, *call_args, **call_kwargs)

        expiry2 = self.expiry_after(preview2, timedelta(days=1))
        real_now = review_module._utcnow
        clock = {"after_expiry": False}

        def observed_now():
            return expiry2 if clock["after_expiry"] else real_now()

        with patch.object(aggregate, "create", side_effect=pause), \
                patch.object(review_module, "_utcnow", side_effect=observed_now), \
                ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.rpc, "candidate_review_approve", args2,
                                 self.env.tokens["reviewer"])
            self.assertTrue(held.wait(10), "decision claim create not reached")
            clock["after_expiry"] = True
            release.set()
            result = future.result(timeout=20)
        self.assertTrue(result.get("isError"), result)
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(self.candidate_row(captured2["id"])["status"], "pending")
        self.assertIsNone(self.candidate_row(captured2["id"])["payload"].get("decision"))

    def test_revocation_after_sealed_decision_denies_recovery_and_preserves_order(self):
        captured, preview, args = self.capture_preview(
            content="Candidate revoked synthetic fact.",
            request_id="candidate-revoked-capture", approve_request="candidate-revoked-approve")
        original_update = self.env.aggregate.update

        def interrupt_before_dispatch(*call_args, **call_kwargs):
            if str(call_kwargs.get("request_id", "")).startswith(
                    "candidate-promotion-effect-dispatch:"):
                raise RuntimeError("injected before durable pre-dispatch boundary")
            return original_update(*call_args, **call_kwargs)

        with patch.object(self.env.aggregate, "update", side_effect=interrupt_before_dispatch):
            first = self.rpc("candidate_review_approve", args, self.env.tokens["reviewer"])
        self.assertTrue(first.get("isError"))
        self.assertEqual(self.env.authority_backend.documents, {})
        self.env.registry.revoke_capability(
            self.env.records["reviewer"]["principal_id"], "proposal_review")
        revoked = self.env.report()
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview, timedelta(days=1))):
            self.refused("candidate_recover", args, self.env.tokens["reviewer"], "request_denied")
            self.refused("candidate_review_approve", args, self.env.tokens["reviewer"], "request_denied")
            # Read-only receipt remains available and still reports no authority effect.
            lookup = self.ok("candidate_decision_receipt", {
                "candidate_id": captured["id"], "request_id": args["request_id"],
            }, self.env.tokens["receipt"])
        self.assertEqual(self.env.report(), revoked)
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertTrue(lookup["committed"] and lookup["read_only"])
        self.assertFalse(lookup["authority_effect"]["confirmed"])
        self.assertEqual(lookup["authority_effect"]["state"], "reserved_not_applied")
        gate = self.env.registry._find_principal(
            self.env.records["reviewer"]["principal_id"])["_source"]["protected_review_gate"]
        self.assertEqual((gate["epoch"], gate["decision_id"] is not None), (1, True))

    def test_missing_or_removed_evidence_key_fails_closed_before_new_effects(self):
        captured = self.ok("candidate_capture", {
            "turn_id": "candidate-key-turn", "content": "synthetic source",
            "facts": ["Candidate missing key synthetic fact."],
            "request_id": "candidate-key-capture",
        }, self.env.tokens["proposer"])["candidates"][0]
        before = self.env.report()
        original_secret = self.env.aggregate._evidence_secret
        try:
            self.env.aggregate._evidence_secret = None
            self.refused("candidate_review_preview", {
                "candidate_id": captured["id"], "operation": "candidate_review_approve",
            }, self.env.tokens["reviewer"], "protected_review_unavailable")
            self.assertEqual(self.env.report(), before)
        finally:
            self.env.aggregate._evidence_secret = original_secret
        preview = self.ok("candidate_review_preview", {
            "candidate_id": captured["id"], "operation": "candidate_review_approve",
        }, self.env.tokens["reviewer"])
        args = {
            "candidate_id": captured["id"],
            "confirmed_content_sha256": captured["confirmation_sha256"],
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_revision": preview["revision"],
            "request_id": "candidate-key-approve",
        }
        before_approve = self.env.report()
        gate_before = self.env.registry._find_principal(
            self.env.records["reviewer"]["principal_id"])["_source"]["protected_review_gate"]
        try:
            self.env.aggregate._evidence_secret = None
            self.refused("candidate_review_approve", args, self.env.tokens["reviewer"],
                         "protected_review_unavailable")
            self.assertEqual(self.env.report(), before_approve)
            gate_after = self.env.registry._find_principal(
                self.env.records["reviewer"]["principal_id"])["_source"]["protected_review_gate"]
            self.assertEqual(gate_after, gate_before)
        finally:
            self.env.aggregate._evidence_secret = original_secret
        approved = self.ok("candidate_review_approve", args, self.env.tokens["reviewer"])
        self.assertEqual((approved["status"], approved["authority_status"]), ("approved", "active"))
        self.assertEqual(len(self.env.authority_backend.documents), 1)

    def test_lost_seal_ack_recovers_after_expiry_without_new_decision(self):
        captured, preview, args = self.capture_preview(
            content="Candidate lost seal synthetic fact.",
            request_id="candidate-seal-capture", approve_request="candidate-seal-approve")
        original_update = self.env.aggregate.update
        lost = {"done": False}

        def lose_seal_ack(*call_args, **call_kwargs):
            response = original_update(*call_args, **call_kwargs)
            if (not lost["done"]
                    and str(call_kwargs.get("request_id", "")).startswith("candidate-claim-proof:")):
                lost["done"] = True
                raise RuntimeError("seal acknowledgement lost")
            return response

        with patch.object(self.env.aggregate, "update", side_effect=lose_seal_ack):
            first = self.rpc("candidate_review_approve", args, self.env.tokens["reviewer"])
        self.assertTrue(first.get("isError"))
        self.assertTrue(lost["done"])
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(self.candidate_row(captured["id"])["status"], "pending")
        self.assertEqual(self.env.aggregate.get("review-claim-" + captured["id"])["revision"], 2)
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=self.expiry_after(preview, timedelta(days=1))):
            recovered = self.ok("candidate_recover", args, self.env.tokens["reviewer"])
        self.assertEqual(recovered["authority_status"], "active")
        self.assertEqual(recovered["decision_gate_epoch"], 1)
        self.assertEqual(len(self.env.authority_backend.documents), 1)
        self.assertEqual(self.candidate_row(captured["id"])["status"], "reviewed")


class CandidateRecoveryCrossProcessTests(unittest.TestCase):
    def setUp(self):
        self.env = ProposalEnvironment()
        self.server = _FixtureServer(self.env)
        self.addCleanup(self.server.close)
        self.worker = Path(__file__).with_name("protected_candidate_recovery_worker.py")
        self.proposer = self.env.principal("proposer")
        self.reviewer = self.env.registry.authenticate(
            self.env.tokens["reviewer"], workspace=self.env.workspace)

    def spawn_worker(self, config):
        env = {key: value for key, value in os.environ.items()
               if key not in ("PYTHONPATH", "PYTHONHOME")}
        env["HOME"] = "/tmp/emptyhome"
        return subprocess.Popen(
            [sys.executable, str(self.worker), json.dumps(config)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            cwd=str(Path(__file__).resolve().parents[1]))

    def finish_worker(self, proc):
        stdout, stderr = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, stderr)
        return json.loads(stdout.strip().splitlines()[-1])

    def wait_killed(self, proc):
        stdout, stderr = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, -signal.SIGKILL, (stdout, stderr))
        return stdout

    def prepare_candidate(self, label, content):
        from palimpsest.opensearch_candidates import OpenSearchCandidateService
        candidates = OpenSearchCandidateService(self.env.aggregate)
        captured = candidates.capture(
            "cross-" + label + "-turn", "synthetic source", [content],
            request_id="cross-" + label + "-capture",
            owner_actor=self.proposer.principal_id)["candidates"][0]
        preview = review_module.preview(
            candidates, self.env.authority, captured["id"], "candidate_review_approve",
            self.reviewer, self.env.registry.require_live_protected_capability)
        args = {
            "candidate_id": captured["id"],
            "confirmed_content_sha256": captured["confirmation_sha256"],
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_revision": preview["revision"],
            "request_id": "cross-" + label + "-approve",
        }
        expected_memory_id = self.env.authority.request_ident(
            "candidate-promotion:" + captured["id"])
        common = {
            "server_url": self.server.url, "namespace": self.env.namespace,
            "workspace": self.env.workspace,
            "evidence_key_hex": self.env.evidence_key.hex(),
            "token": self.env.tokens["reviewer"], "mode": "approve",
            "candidate_id": captured["id"],
            "confirmed_content_sha256": captured["confirmation_sha256"],
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_revision": preview["revision"], "request_id": args["request_id"],
        }
        return captured, preview, args, expected_memory_id, common

    def expired_config(self, preview, common):
        expiry = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        return {**common, "now": (expiry + timedelta(days=1)).isoformat()}

    def receipt_config(self, captured, args, expiry, token_name="receipt"):
        return {
            "server_url": self.server.url, "namespace": self.env.namespace,
            "workspace": self.env.workspace,
            "evidence_key_hex": self.env.evidence_key.hex(),
            "token": self.env.tokens[token_name], "mode": "receipt",
            "candidate_id": captured["id"], "request_id": args["request_id"],
            "now": (expiry + timedelta(days=1)).isoformat(),
        }

    def test_fresh_processes_recover_never_dispatched_work_after_expiry_exactly_once(self):
        captured, preview, args, expected_memory_id, common = self.prepare_candidate(
            "pre-dispatch", "Cross-process pre-dispatch candidate recovery fact.")
        killed = self.spawn_worker({**common, "kill_at": "before_dispatch"})
        self.wait_killed(killed)
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(self.env.aggregate.get(captured["id"])["status"], "reviewed")
        self.assertEqual(
            self.env.aggregate.get("review-effect-" + captured["id"])["payload"]["state"],
            "reserved")
        recovery = self.expired_config(preview, common)
        first_proc = self.spawn_worker(recovery)
        second_proc = self.spawn_worker(recovery)
        outcomes = [self.finish_worker(first_proc), self.finish_worker(second_proc)]
        for outcome in outcomes:
            if outcome["outcome"] == "refused":
                self.assertEqual(outcome["code"], "conflict", outcome)
            else:
                self.assertEqual(outcome["outcome"], "approved", outcome)
                self.assertEqual(outcome["memory_id"], expected_memory_id, outcome)
                self.assertEqual(outcome["authority_status"], "active", outcome)
                self.assertTrue(outcome["authority_promoted"], outcome)
                self.assertTrue(outcome["replayed"], outcome)
                self.assertEqual(outcome["epoch"], 1, outcome)
        self.assertIn("approved", [o["outcome"] for o in outcomes])
        self.assertEqual(len(self.env.authority_backend.documents), 1)
        self.assertEqual(self.env.authority.inspect(expected_memory_id)["content"],
                         "Cross-process pre-dispatch candidate recovery fact.")
        row = self.env.aggregate.get(captured["id"])
        self.assertEqual((row["status"], len(row["audit"])), ("reviewed", 1))
        effect = self.env.aggregate.get("review-effect-" + captured["id"])
        self.assertEqual(effect["payload"]["state"], "applied_observed")
        gate = self.env.registry._find_principal(
            self.env.records["reviewer"]["principal_id"])["_source"]["protected_review_gate"]
        self.assertEqual(gate["epoch"], 1)

        expiry = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        receipt = self.finish_worker(self.spawn_worker(
            self.receipt_config(captured, args, expiry)))
        self.assertEqual(receipt["outcome"], "receipt")
        self.assertTrue(receipt["committed"] and receipt["read_only"])
        self.assertTrue(receipt["authority_effect"]["confirmed"])
        self.assertEqual(receipt["authority_effect"]["state"], "active_revision_1")
        self.assertEqual(receipt["authority_effect"]["memory_id"], expected_memory_id)

    def test_fresh_processes_fail_closed_after_dispatch_kill_with_missing_target(self):
        captured, preview, args, expected_memory_id, common = self.prepare_candidate(
            "post-dispatch", "Cross-process post-dispatch missing target fact.")
        killed = self.spawn_worker({**common, "kill_at": "after_dispatch_before_apply"})
        self.wait_killed(killed)
        effect = self.env.aggregate.get("review-effect-" + captured["id"])
        self.assertEqual(effect["payload"]["state"], "dispatched")
        self.assertEqual(self.env.authority_backend.documents, {})
        interrupted = self.env.report()
        writes_before = len(self.server.writes)
        recovery = self.expired_config(preview, common)
        recovery_procs = [self.spawn_worker(recovery), self.spawn_worker(recovery)]
        outcomes = [self.finish_worker(proc) for proc in recovery_procs]
        self.assertEqual(outcomes, [{"outcome": "refused", "code": "conflict"}] * 2, outcomes)
        expiry = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        receipt = self.finish_worker(self.spawn_worker(
            self.receipt_config(captured, args, expiry)))
        self.assertEqual(receipt["outcome"], "receipt")
        self.assertFalse(receipt["authority_effect"]["confirmed"])
        self.assertEqual(receipt["authority_effect"]["state"], "unconfirmed")
        self.assertEqual(receipt["authority_effect"]["provenance"], "dispatched")
        self.assertIsNone(receipt["authority_effect"]["memory_id"])
        self.assertEqual(receipt["authority_effect"]["expected_memory_id"], expected_memory_id)
        self.assertEqual(len(self.server.writes), writes_before)
        self.assertEqual(self.env.report(), interrupted)
        self.assertEqual(
            self.env.aggregate.get("review-effect-" + captured["id"])["payload"]["state"],
            "dispatched")
        self.assertNotIn(expected_memory_id, self.env.authority_backend.documents)

    def test_fresh_processes_fail_closed_when_applied_target_removed_before_provenance(self):
        captured, preview, args, expected_memory_id, common = self.prepare_candidate(
            "applied-removed", "Cross-process applied then removed candidate fact.")
        killed = self.spawn_worker({**common, "kill_at": "after_apply_before_provenance"})
        self.wait_killed(killed)
        self.assertIn(expected_memory_id, self.env.authority_backend.documents)
        effect = self.env.aggregate.get("review-effect-" + captured["id"])
        self.assertEqual(effect["payload"]["state"], "dispatched")
        self.env.authority_backend.documents.pop(expected_memory_id)
        self.assertNotIn(expected_memory_id, self.env.authority_backend.documents)
        interrupted = self.env.report()
        writes_before = len(self.server.writes)
        recovery = self.expired_config(preview, common)
        recovery_procs = [self.spawn_worker(recovery), self.spawn_worker(recovery)]
        outcomes = [self.finish_worker(proc) for proc in recovery_procs]
        self.assertEqual(outcomes, [{"outcome": "refused", "code": "conflict"}] * 2, outcomes)
        expiry = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        receipt = self.finish_worker(self.spawn_worker(
            self.receipt_config(captured, args, expiry)))
        self.assertFalse(receipt["authority_effect"]["confirmed"])
        self.assertEqual(receipt["authority_effect"]["state"], "unconfirmed")
        self.assertEqual(receipt["authority_effect"]["provenance"], "dispatched")
        self.assertIsNone(receipt["authority_effect"]["memory_id"])
        self.assertEqual(receipt["authority_effect"]["expected_memory_id"], expected_memory_id)
        self.assertEqual(len(self.server.writes), writes_before)
        self.assertEqual(self.env.report(), interrupted)
        self.assertNotIn(expected_memory_id, self.env.authority_backend.documents)


if __name__ == "__main__":
    unittest.main()
