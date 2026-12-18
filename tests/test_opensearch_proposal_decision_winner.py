"""Proposal-scoped durable decision winner and interruption reconciliation tests.

Synthetic in-memory OpenSearch fixture only.  Exercises deterministic
approve/reject races, competing approvals, crash-after-claim and crash-after-
apply for add/edit/forget, exact-identity reconciliation, and expired
uncommitted claims.  No live endpoint or production state is touched.
"""
from __future__ import annotations

import copy
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from starlette.testclient import TestClient

from palimpsest import opensearch_proposal_review as proposals
from tests.test_opensearch_protected_proposals import ProposalEnvironment


def _body_text(body):
    if body is None:
        return ""
    if isinstance(body, (bytes, bytearray)):
        return bytes(body).decode("utf-8", "replace")
    if isinstance(body, str):
        return body
    try:
        return json.dumps(body, sort_keys=True, ensure_ascii=True)
    except TypeError:
        return repr(body)


def _is_authority_mutation(request):
    method = request["method"]
    route = request["path"].partition("?")[0]
    if "_bulk" in route:
        return True
    return method in ("PUT", "POST", "DELETE") and route not in ("/_search", "/_mget")


def _is_target_or_bulk(request, target):
    if not _is_authority_mutation(request):
        return False
    route = request["path"].partition("?")[0]
    if "_bulk" in route:
        return True
    if target and target in request["path"]:
        return True
    return bool(target and target in _body_text(request["body"]))


class AuthorityTrace:
    """Single complete transport trace for authority backend requests.

    Wraps ``_request`` exactly once and records every method/path/body
    (including bulk payloads).  Never chain it with another wrapper on the same
    backend: that is how the previous nested mock shadowed the write tracker.
    """

    def __init__(self, backend):
        self.backend = backend
        self.requests = []
        self._original = backend._request
        self._patch = None

    def start(self):
        original = self._original

        def record(method, path, body=None, **kwargs):
            self.requests.append({
                "method": method,
                "path": str(path),
                "body": copy.deepcopy(body),
            })
            return original(method, path, body, **kwargs)

        self._patch = patch.object(self.backend, "_request", side_effect=record)
        self._patch.__enter__()
        return self

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self._patch.__exit__(*exc)

    def mutations(self):
        return [request for request in self.requests if _is_authority_mutation(request)]

    def target_or_bulk(self, target):
        return [request for request in self.mutations()
                if _is_target_or_bulk(request, target)]


class _Harness:
    def __init__(self, case, **environment_options):
        self.case = case
        self.env = ProposalEnvironment(**environment_options)
        self.client = TestClient(
            self.env.app, base_url="http://127.0.0.1:15321", client=("127.0.0.1", 12345))
        self.client.__enter__()

    def close(self):
        self.client.__exit__(None, None, None)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def rpc(self, name, arguments, token="proposer"):
        result = self.client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": name, "arguments": arguments}}).json()["result"]
        if not result.get("isError") and "structuredContent" not in result:
            result["structuredContent"] = json.loads(result["content"][0]["text"])
        return result

    def tokens_for(self, name_or_token):
        return self.env.tokens[name_or_token] if name_or_token in self.env.tokens else name_or_token

    def ok(self, name, arguments, token="proposer"):
        result = self.rpc(name, arguments, self.tokens_for(token))
        self.case.assertFalse(result.get("isError"), result)
        return result["structuredContent"]

    def refused(self, name, arguments, token="proposer", code=None):
        result = self.rpc(name, arguments, self.tokens_for(token))
        self.case.assertTrue(result.get("isError"), result)
        text = result["content"][0]["text"]
        if code is not None:
            self.case.assertTrue(text == code or text.endswith(": " + code), (text, code, result))
        return text

    def submit(self, operation, intent, request_id, *, token="proposer", **fields):
        arguments = {"operation": operation, "intent": intent,
                     "request_id": request_id, **fields}
        return self.ok("memory_proposal_submit", arguments, self.env.tokens[token])

    def preview(self, proposal_id, decision="approve", token="reviewer"):
        return self.ok("memory_proposal_preview",
                       {"proposal_id": proposal_id, "decision": decision},
                       self.env.tokens[token])

    def decision_args(self, proposal, preview, request_id, *, decision="approve", **overrides):
        arguments = {
            "proposal_id": preview["proposal_id"],
            "decision": decision,
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_proposal_revision": preview["proposal_revision"],
            "request_id": request_id,
            "confirmed_intent_sha256": preview["intent_sha256"],
            "confirmed_content_sha256": preview["content_sha256"],
        }
        if decision == "reject":
            arguments["confirmed_content_sha256"] = None
            if "reason" not in overrides:
                arguments["reason"] = "Not approved for this protected scope."
        arguments.update(overrides)
        return arguments

    def claim(self, proposal_id):
        return self.env.aggregate.get("proposalclaim-" + proposal_id)

    def claim_absent(self, proposal_id):
        try:
            self.env.aggregate.get("proposalclaim-" + proposal_id)
        except Exception:
            return True
        return False

    def claim_is_provisional_or_absent(self, proposal_id):
        try:
            claim = self.claim(proposal_id)
        except Exception:
            return True
        payload = claim.get("payload") if isinstance(claim, dict) else None
        return (claim.get("revision") == 1 and isinstance(payload, dict)
                and "commit_boundary_proof" not in payload
                and "decision_committed_at" not in payload)

    def decide_events(self):
        return [event for event in self.env.audit.read()
                if event["operation"] == "proposal_decide"]


class ProposalDecisionWinnerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")))
        self.h = _Harness(self)
        self.addCleanup(self.h.close)

    def _instrument_authority(self):
        h = self.h
        writes = []
        original = h.env.authority_backend._request

        def tracked(method, path, body=None, **kwargs):
            route = str(path).partition("?")[0]
            if method in ("PUT", "POST", "DELETE") or "_bulk" in route:
                writes.append((method, route, body))
            return original(method, path, body, **kwargs)

        return writes, patch.object(h.env.authority_backend, "_request", side_effect=tracked)

    def test_authority_transport_trace_is_red_capable_for_target_and_bulk(self):
        h = self.h
        with AuthorityTrace(h.env.authority_backend) as trace:
            created = h.env.authority.remember("Synthetic trace control fact.",
                                               "hermes-builtin:memory", "general")
            target = created["id"]
        self.assertTrue(trace.mutations(), "trace failed to observe a real authority mutation")
        self.assertTrue(trace.target_or_bulk(target),
                        "trace failed to attribute a real target mutation")

        class BulkBackend:
            def _request(self, method, path, body=None, **kwargs):
                return {"errors": False}

        fake = BulkBackend()
        with AuthorityTrace(fake) as bulk_trace:
            fake._request("POST", "/_bulk", body={
                "index": {"_index": "protected-authority", "_id": target}})
        self.assertEqual(len(bulk_trace.mutations()), 1)
        self.assertEqual(len(bulk_trace.target_or_bulk(target)), 1,
                         "trace failed to observe a bulk payload mutation")

        read_only = BulkBackend()
        with AuthorityTrace(read_only) as quiet:
            read_only._request("GET", "/protected-authority/_doc/" + target)
            read_only._request("POST", "/_search", body={"query": {"match_all": {}}})
        self.assertEqual(quiet.mutations(), [])
        self.assertEqual(quiet.target_or_bulk(target), [])

    def test_rejection_winner_has_zero_memory_effects_for_add_edit_forget(self):
        # Add: approve is suspended after its reviewer credential CAS but before
        # the proposal claim and memory apply; the reject commits as winner.
        h = self.h
        add = h.submit("add", "Reject-winner add race.", "race-add",
                       content="Synthetic reject-winner add fact.",
                       source="hermes-builtin:memory", category="general")
        approve_preview = h.preview(add["proposal_id"], token="reviewer")
        reject_preview = h.preview(add["proposal_id"], "reject", token="reviewer_two")
        approve_args = h.decision_args(add, approve_preview, "race-add-approve")
        reject_args = h.decision_args(add, reject_preview, "race-add-reject", decision="reject")
        original_claim = h.env.registry.claim_protected_review_decision
        held, release = threading.Event(), threading.Event()

        def hold_approver(principal, capability, *, decision_id, now=None):
            claim = original_claim(principal, capability, decision_id=decision_id, now=now)
            if principal.principal_id == h.env.records["reviewer"]["principal_id"]:
                held.set()
                self.assertTrue(release.wait(15), "reject timed out")
            return claim

        trace = AuthorityTrace(h.env.authority_backend)
        with patch.object(h.env.registry, "claim_protected_review_decision",
                          side_effect=hold_approver), trace, \
                ThreadPoolExecutor(max_workers=1) as pool:
            approval = pool.submit(h.rpc, "memory_proposal_decide", approve_args,
                                   h.env.tokens["reviewer"])
            self.assertTrue(held.wait(10), "approval did not reach credential claim")
            winner = h.ok("memory_proposal_decide", reject_args, h.env.tokens["reviewer_two"])
            self.assertEqual(winner["status"], "rejected")
            self.assertEqual(h.env.authority_backend.documents, {})
            self.assertEqual(trace.mutations(), [])
            self.assertEqual(trace.target_or_bulk(approve_preview["target"]), [])
            release.set()
            loser = approval.result(timeout=15)
        self.assertTrue(loser.get("isError"), loser)
        self.assertIn("conflict", loser["content"][0]["text"])
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(trace.mutations(), [])
        self.assertEqual(trace.target_or_bulk(approve_preview["target"]), [])
        checked = h.env.aggregate.get(add["proposal_id"])
        self.assertEqual(checked["payload"]["decision"], "rejected")
        receipt = h.ok("memory_proposal_receipt", {
            "proposal_id": add["proposal_id"], "request_id": "race-add-reject",
        }, h.env.tokens["receipt"])["receipt"]
        self.assertEqual(receipt["decision"], "rejected")
        self.assertIsNone(receipt["resulting_revision"])
        claim = h.claim(add["proposal_id"])
        self.assertEqual(claim["payload"]["decision"], "reject")
        self.assertEqual(claim["payload"]["reviewer_principal_id"],
                         h.env.records["reviewer_two"]["principal_id"])
        self.assertEqual(claim["payload"]["preview_expires_at"], reject_preview["expires_at"])
        self.assertLess(claim["payload"]["decision_committed_at"],
                        claim["payload"]["preview_expires_at"])
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 1)

        # Edit and forget: the same deterministic rejection-winner race leaves
        # the seeded target document byte-for-byte unchanged.
        for operation in ("edit", "forget"):
            with self.subTest(operation=operation):
                with _Harness(self) as sub:
                    seed = sub.env.authority.remember(
                        "Synthetic reject-winner base fact.", "hermes-builtin:memory", "general")
                    target = seed["id"]
                    before_doc = copy.deepcopy(sub.env.authority_backend.documents[target])
                    fields = {
                        "edit": {"target": target, "expected_revision": 1,
                                 "content": "Synthetic reject-winner edited fact.",
                                 "source": "hermes-builtin:memory"},
                        "forget": {"target": target, "expected_revision": 1},
                    }[operation]
                    prop = sub.submit(operation, f"Reject-winner {operation} race.",
                                      f"race-{operation}", **fields)
                    approve_prev = sub.preview(prop["proposal_id"], token="reviewer")
                    reject_prev = sub.preview(prop["proposal_id"], "reject", token="reviewer_two")
                    approve_args = sub.decision_args(
                        prop, approve_prev, f"race-{operation}-approve")
                    reject_args = sub.decision_args(
                        prop, reject_prev, f"race-{operation}-reject", decision="reject")
                    original_claim = sub.env.registry.claim_protected_review_decision
                    held, release = threading.Event(), threading.Event()

                    def hold(principal, capability, *, decision_id, now=None):
                        claim = original_claim(principal, capability,
                                               decision_id=decision_id, now=now)
                        if principal.principal_id == sub.env.records["reviewer"]["principal_id"]:
                            held.set()
                            self.assertTrue(release.wait(15), "reject timed out")
                        return claim

                    sub_trace = AuthorityTrace(sub.env.authority_backend)
                    with patch.object(sub.env.registry, "claim_protected_review_decision",
                                      side_effect=hold), sub_trace, \
                            ThreadPoolExecutor(max_workers=1) as pool:
                        approval = pool.submit(
                            sub.rpc, "memory_proposal_decide", approve_args,
                            sub.env.tokens["reviewer"])
                        self.assertTrue(held.wait(10))
                        winner = sub.ok("memory_proposal_decide", reject_args,
                                        sub.env.tokens["reviewer_two"])
                        self.assertEqual(winner["status"], "rejected")
                        self.assertEqual(sub_trace.mutations(), [])
                        self.assertEqual(sub_trace.target_or_bulk(target), [])
                        release.set()
                        loser = approval.result(timeout=15)
                    self.assertTrue(loser.get("isError"))
                    self.assertIn("conflict", loser["content"][0]["text"])
                    self.assertEqual(sub_trace.mutations(), [])
                    self.assertEqual(sub_trace.target_or_bulk(target), [])
                    self.assertEqual(sub.env.authority_backend.documents[target], before_doc)
                    self.assertEqual(sub.claim(prop["proposal_id"])["payload"]["decision"], "reject")

    def test_approve_winner_preempts_later_rejection_and_competing_approval(self):
        # Approve claims the proposal winner before apply; a competing rejection
        # and a distinct competing approval both refuse without effects.
        h = self.h
        add = h.submit("add", "Approve-winner race.", "race-approve",
                       content="Synthetic approve-winner fact.",
                       source="hermes-builtin:memory", category="general")
        first = h.preview(add["proposal_id"], token="reviewer")
        second = h.preview(add["proposal_id"], token="reviewer_two")
        reject_preview = h.ok("memory_proposal_preview", {
            "proposal_id": add["proposal_id"], "decision": "reject",
        }, h.env.tokens["reviewer_two"])
        first_args = h.decision_args(add, first, "race-approve-first")
        second_args = h.decision_args(add, second, "race-approve-second")
        reject_args = h.decision_args(add, reject_preview, "race-approve-reject",
                                      decision="reject")
        actual_remember = h.env.authority.remember
        reached, release = threading.Event(), threading.Event()

        def hold_after_claim(*args, **kwargs):
            reached.set()
            self.assertTrue(release.wait(15), "challenger timed out")
            return actual_remember(*args, **kwargs)

        with patch.object(h.env.authority, "remember", side_effect=hold_after_claim), \
                ThreadPoolExecutor(max_workers=1) as pool:
            approval = pool.submit(h.rpc, "memory_proposal_decide", first_args,
                                   h.env.tokens["reviewer"])
            self.assertTrue(reached.wait(10), "approval did not reach post-claim apply boundary")
            # The durable winner already exists before any authority mutation.
            self.assertEqual(h.claim(add["proposal_id"])["payload"]["decision"], "approve")
            self.assertEqual(h.env.authority_backend.documents, {})
            rejected_loser = h.refused("memory_proposal_decide", reject_args,
                                       h.env.tokens["reviewer_two"], "conflict")
            self.assertEqual(h.env.authority_backend.documents, {})
            competing_loser = h.refused("memory_proposal_decide", second_args,
                                        h.env.tokens["reviewer_two"], "conflict")
            self.assertEqual(h.env.authority_backend.documents, {})
            release.set()
            winner = approval.result(timeout=15)
        self.assertFalse(winner.get("isError"), winner)
        approved = winner["structuredContent"]
        self.assertEqual((approved["status"], approved["decision"]), ("approved", "approved"))
        self.assertEqual(len(h.env.authority_backend.documents), 1)
        self.assertEqual(h.env.authority_backend.documents[first["target"]]["_source"]["content"],
                         "Synthetic approve-winner fact.")
        row = h.env.aggregate.get(add["proposal_id"])
        self.assertEqual((row["status"], row["revision"]), ("reviewed", 2))
        self.assertEqual(row["payload"]["review_actor"],
                         h.env.records["reviewer"]["principal_id"])
        claim = h.claim(add["proposal_id"])
        self.assertEqual(claim["payload"]["reviewer_principal_id"],
                         h.env.records["reviewer"]["principal_id"])
        self.assertEqual(claim["payload"]["request_id"], "race-approve-first")
        confirmed = [e for e in h.decide_events() if e["outcome"] == "confirmed"]
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(confirmed[0]["principal"], h.env.records["reviewer"]["principal_id"])
        receipt = h.ok("memory_proposal_receipt", {
            "proposal_id": add["proposal_id"], "request_id": "race-approve-first",
        }, h.env.tokens["receipt"])["receipt"]
        self.assertEqual(receipt["decision"], "approved")
        self.assertEqual(receipt["resulting_revision"], 1)
        for rejected_request in ("race-approve-second", "race-approve-reject"):
            h.refused("memory_proposal_receipt", {
                "proposal_id": add["proposal_id"], "request_id": rejected_request,
            }, h.env.tokens["receipt"], "not_found")

    def _interrupt_before_dispatch(self, proposal_id):
        original_update = self.h.env.aggregate.update

        def interrupt(*call_args, **call_kwargs):
            if (call_kwargs.get("request_id") == "proposal-effect-dispatch:" + proposal_id):
                raise RuntimeError("simulated crash before durable pre-dispatch boundary")
            return original_update(*call_args, **call_kwargs)

        return patch.object(self.h.env.aggregate, "update", side_effect=interrupt)

    def test_crash_after_claim_reconciles_exactly_for_add_edit_forget(self):
        h = self.h
        steps = []

        add = h.submit("add", "Crash-after-claim add.", "sac-add",
                       content="Synthetic SAC add fact.",
                       source="hermes-builtin:memory", category="general")
        add_preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, add_preview, "sac-add-decide")
        with self._interrupt_before_dispatch(add["proposal_id"]):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(h.claim(add["proposal_id"])["payload"]["decision"], "approve")
        self.assertEqual(
            h.env.aggregate.get("proposaleffect-" + add["proposal_id"])["payload"]["state"],
            "reserved")
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
        # A blind retry with a different request id cannot replace the durable winner.
        h.refused("memory_proposal_decide", {**args, "request_id": "sac-add-blind"},
                  h.env.tokens["reviewer"], "conflict")
        self.assertEqual(h.env.authority_backend.documents, {})
        # Exact retry reconciles the uncommitted claim and applies once.
        approved = h.ok("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertEqual((approved["status"], approved["revision"]), ("approved", 1))
        target = add_preview["target"]
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["content"],
                         "Synthetic SAC add fact.")
        self.assertEqual(
            h.env.aggregate.get("proposaleffect-" + add["proposal_id"])["payload"]["state"],
            "applied_observed")
        claim_epoch = h.claim(add["proposal_id"])["payload"]["decision_gate_epoch"]
        self.assertEqual(approved["operation_receipt"]["decision_gate_epoch"], claim_epoch)
        steps.append(("add", target, 1, "sac-add-decide"))

        edit = h.submit("edit", "Crash-after-claim edit.", "sac-edit",
                        target=target, expected_revision=1,
                        content="Synthetic SAC edited fact.",
                        source="hermes-builtin:memory")
        edit_preview = h.preview(edit["proposal_id"])
        edit_args = h.decision_args(edit, edit_preview, "sac-edit-decide")
        with self._interrupt_before_dispatch(edit["proposal_id"]):
            failed = h.rpc("memory_proposal_decide", edit_args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["revision"], 1)
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["content"],
                         "Synthetic SAC add fact.")
        self.assertEqual(
            h.env.aggregate.get("proposaleffect-" + edit["proposal_id"])["payload"]["state"],
            "reserved")
        self.assertEqual(h.env.aggregate.get(edit["proposal_id"])["status"], "pending")
        h.refused("memory_proposal_decide", {**edit_args, "request_id": "sac-edit-blind"},
                  h.env.tokens["reviewer"], "conflict")
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["revision"], 1)
        edited = h.ok("memory_proposal_decide", edit_args, h.env.tokens["reviewer"])
        self.assertEqual((edited["status"], edited["revision"]), ("approved", 2))
        row = h.env.authority_backend.documents[target]["_source"]
        self.assertEqual((row["content"], row["revision"]), ("Synthetic SAC edited fact.", 2))
        self.assertEqual(len(row["correction_events"]), 1)
        self.assertEqual(
            h.env.aggregate.get("proposaleffect-" + edit["proposal_id"])["payload"]["state"],
            "applied_observed")
        steps.append(("edit", target, 2, "sac-edit-decide"))

        forget = h.submit("forget", "Crash-after-claim forget.", "sac-forget",
                          target=target, expected_revision=2)
        forget_preview = h.preview(forget["proposal_id"])
        forget_args = h.decision_args(forget, forget_preview, "sac-forget-decide")
        with self._interrupt_before_dispatch(forget["proposal_id"]):
            failed = h.rpc("memory_proposal_decide", forget_args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["state"], "active")
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["revision"], 2)
        self.assertEqual(
            h.env.aggregate.get("proposaleffect-" + forget["proposal_id"])["payload"]["state"],
            "reserved")
        self.assertEqual(h.env.aggregate.get(forget["proposal_id"])["status"], "pending")
        h.refused("memory_proposal_decide", {**forget_args, "request_id": "sac-forget-blind"},
                  h.env.tokens["reviewer"], "conflict")
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["state"], "active")
        forgotten = h.ok("memory_proposal_decide", forget_args, h.env.tokens["reviewer"])
        self.assertEqual((forgotten["status"], forgotten["revision"]), ("approved", 3))
        tombstone = h.env.authority_backend.documents[target]["_source"]
        self.assertEqual((tombstone["state"], tombstone["revision"]), ("forgotten", 3))
        self.assertEqual(tombstone["retention_receipt"]["actor"],
                         h.env.records["reviewer"]["principal_id"])
        self.assertEqual(
            h.env.aggregate.get("proposaleffect-" + forget["proposal_id"])["payload"]["state"],
            "applied_observed")
        steps.append(("forget", target, 3, "sac-forget-decide"))

        for operation, expected_target, expected_revision, request_id in steps:
            with self.subTest(operation=operation):
                receipt = h.ok("memory_proposal_receipt", {
                    "proposal_id": {"add": add, "edit": edit, "forget": forget}[operation]["proposal_id"],
                    "request_id": request_id,
                }, h.env.tokens["receipt"])["receipt"]
                self.assertEqual(receipt["decision"], "approved")
                self.assertEqual(receipt["target"], expected_target)
                self.assertEqual(receipt["resulting_revision"], expected_revision)
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 3)

    def test_crash_after_apply_reconciles_without_duplicate_effects_for_add_edit_forget(self):
        h = self.h
        receipts = []
        target = None

        add = h.submit("add", "Crash-after-apply add.", "sap-add",
                       content="Synthetic SAP add fact.",
                       source="hermes-builtin:memory", category="general")
        add_preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, add_preview, "sap-add-decide")
        original_review = h.env.aggregate.review
        crash_once = {"count": 0}

        def crash_review(*a, **kw):
            crash_once["count"] += 1
            if crash_once["count"] == 1:
                raise RuntimeError("simulated crash after apply before review commit")
            return original_review(*a, **kw)

        with patch.object(h.env.aggregate, "review", side_effect=crash_review):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        target = add_preview["target"]
        self.assertEqual(len(h.env.authority_backend.documents), 1)
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["content"],
                         "Synthetic SAP add fact.")
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
        self.assertEqual(h.claim(add["proposal_id"])["payload"]["decision"], "approve")
        h.refused("memory_proposal_receipt", {
            "proposal_id": add["proposal_id"], "request_id": "sap-add-decide",
        }, h.env.tokens["receipt"], "not_found")
        # Blind retry with a different request id cannot duplicate or steal the effect.
        h.refused("memory_proposal_decide", {**args, "request_id": "sap-add-blind"},
                  h.env.tokens["reviewer"], "conflict")
        self.assertEqual(len(h.env.authority_backend.documents), 1)
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["revision"], 1)
        # Exact retry reconciles the applied effect without any authority write.
        writes, track = self._instrument_authority()
        with track:
            approved = h.ok("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertEqual(writes, [])
        self.assertEqual((approved["status"], approved["revision"]), ("approved", 1))
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["revision"], 1)
        row = h.env.aggregate.get(add["proposal_id"])
        self.assertEqual((row["status"], row["revision"]), ("reviewed", 2))
        receipts.append(("add", add["proposal_id"], "sap-add-decide", target, 1))

        edit = h.submit("edit", "Crash-after-apply edit.", "sap-edit",
                        target=target, expected_revision=1,
                        content="Synthetic SAP edited fact.",
                        source="hermes-builtin:memory")
        edit_preview = h.preview(edit["proposal_id"])
        edit_args = h.decision_args(edit, edit_preview, "sap-edit-decide")
        original_review = h.env.aggregate.review
        crash_once = {"count": 0}

        def crash_review_edit(*a, **kw):
            crash_once["count"] += 1
            if crash_once["count"] == 1:
                raise RuntimeError("simulated crash after apply before review commit")
            return original_review(*a, **kw)

        with patch.object(h.env.aggregate, "review", side_effect=crash_review_edit):
            failed = h.rpc("memory_proposal_decide", edit_args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        row = h.env.authority_backend.documents[target]["_source"]
        self.assertEqual((row["revision"], row["content"]), (2, "Synthetic SAP edited fact."))
        self.assertEqual(len(row["correction_events"]), 1)
        self.assertEqual(h.env.aggregate.get(edit["proposal_id"])["status"], "pending")
        h.refused("memory_proposal_receipt", {
            "proposal_id": edit["proposal_id"], "request_id": "sap-edit-decide",
        }, h.env.tokens["receipt"], "not_found")
        h.refused("memory_proposal_decide", {**edit_args, "request_id": "sap-edit-blind"},
                  h.env.tokens["reviewer"], "conflict")
        row = h.env.authority_backend.documents[target]["_source"]
        self.assertEqual((row["revision"], len(row["correction_events"])), (2, 1))
        writes, track = self._instrument_authority()
        with track:
            edited = h.ok("memory_proposal_decide", edit_args, h.env.tokens["reviewer"])
        self.assertEqual(writes, [])
        self.assertEqual((edited["status"], edited["revision"]), ("approved", 2))
        row = h.env.authority_backend.documents[target]["_source"]
        self.assertEqual((row["revision"], len(row["correction_events"])), (2, 1))
        self.assertEqual(h.env.aggregate.get(edit["proposal_id"])["status"], "reviewed")
        receipts.append(("edit", edit["proposal_id"], "sap-edit-decide", target, 2))

        forget = h.submit("forget", "Crash-after-apply forget.", "sap-forget",
                          target=target, expected_revision=2)
        forget_preview = h.preview(forget["proposal_id"])
        forget_args = h.decision_args(forget, forget_preview, "sap-forget-decide")
        original_review = h.env.aggregate.review
        crash_once = {"count": 0}

        def crash_review_forget(*a, **kw):
            crash_once["count"] += 1
            if crash_once["count"] == 1:
                raise RuntimeError("simulated crash after apply before review commit")
            return original_review(*a, **kw)

        with patch.object(h.env.aggregate, "review", side_effect=crash_review_forget):
            failed = h.rpc("memory_proposal_decide", forget_args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        row = h.env.authority_backend.documents[target]["_source"]
        self.assertEqual((row["state"], row["revision"]), ("forgotten", 3))
        self.assertEqual(h.env.aggregate.get(forget["proposal_id"])["status"], "pending")
        h.refused("memory_proposal_receipt", {
            "proposal_id": forget["proposal_id"], "request_id": "sap-forget-decide",
        }, h.env.tokens["receipt"], "not_found")
        h.refused("memory_proposal_decide", {**forget_args, "request_id": "sap-forget-blind"},
                  h.env.tokens["reviewer"], "conflict")
        row = h.env.authority_backend.documents[target]["_source"]
        self.assertEqual((row["state"], row["revision"]), ("forgotten", 3))
        writes, track = self._instrument_authority()
        with track:
            forgotten = h.ok("memory_proposal_decide", forget_args, h.env.tokens["reviewer"])
        self.assertEqual(writes, [])
        self.assertEqual((forgotten["status"], forgotten["revision"]), ("approved", 3))
        row = h.env.authority_backend.documents[target]["_source"]
        self.assertEqual((row["state"], row["revision"]), ("forgotten", 3))
        self.assertEqual(h.env.aggregate.get(forget["proposal_id"])["status"], "reviewed")
        receipts.append(("forget", forget["proposal_id"], "sap-forget-decide", target, 3))

        for operation, proposal_id, request_id, expected_target, expected_revision in receipts:
            with self.subTest(operation=operation):
                receipt = h.ok("memory_proposal_receipt", {
                    "proposal_id": proposal_id, "request_id": request_id,
                }, h.env.tokens["receipt"])["receipt"]
                self.assertEqual(receipt["decision"], "approved")
                self.assertEqual(receipt["target"], expected_target)
                self.assertEqual(receipt["resulting_revision"], expected_revision)
        self.assertEqual(len([doc for doc in h.env.authority_backend.documents.values()
                              if doc["_source"].get("state") in ("active", "forgotten")]), 1)
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 3)

    def test_applied_add_then_removed_after_review_fault_fails_closed_without_writes(self):
        h = self.h
        add = h.submit("add", "Removed applied add.", "removed-applied-add",
                       content="Synthetic removed applied fact.",
                       source="hermes-builtin:memory", category="general")
        preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, preview, "removed-applied-decide")
        with patch.object(h.env.aggregate, "review",
                          side_effect=RuntimeError("fault after apply")):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        target = preview["target"]
        self.assertIn(target, h.env.authority_backend.documents)
        effect = h.env.aggregate.get("proposaleffect-" + add["proposal_id"])
        self.assertEqual(effect["payload"]["state"], "applied_observed")
        self.assertEqual(effect["payload"]["observed_revision"], 1)
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")

        h.env.authority_backend.documents.pop(target)
        self.assertNotIn(target, h.env.authority_backend.documents)
        before_candidates = copy.deepcopy(h.env.candidate_backend.documents)
        before_authority = copy.deepcopy(h.env.authority_backend.documents)
        before_audit = h.env.audit.read()
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        for when in (None, expires + timedelta(seconds=1)):
            context = (nullcontext() if when is None else
                       patch("palimpsest.opensearch_proposal_review._utcnow", return_value=when))
            with context, AuthorityTrace(h.env.authority_backend) as trace:
                retry = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
            self.assertTrue(retry.get("isError"), retry)
            self.assertTrue(retry["content"][0]["text"].endswith("conflict"), retry)
            self.assertEqual(trace.mutations(), [])
            self.assertEqual(trace.target_or_bulk(target), [])
            self.assertNotIn(target, h.env.authority_backend.documents)
            self.assertEqual(h.env.authority_backend.documents, before_authority)
            self.assertEqual(h.env.candidate_backend.documents, before_candidates)
            self.assertEqual(h.env.audit.read(), before_audit)
            self.assertEqual(
                h.env.aggregate.get("proposaleffect-" + add["proposal_id"])["payload"]["state"],
                "applied_observed")
            self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")

    def test_dispatched_apply_then_physical_removal_before_provenance_never_recreates(self):
        h = self.h
        add = h.submit("add", "Removed before provenance add.", "removed-provenance-add",
                       content="Synthetic removed before provenance fact.",
                       source="hermes-builtin:memory", category="general")
        preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, preview, "removed-provenance-decide")
        target = preview["target"]
        original_remember = h.env.authority.remember

        def apply_remove_then_interrupt(*call_args, **call_kwargs):
            result = original_remember(*call_args, **call_kwargs)
            self.assertEqual(result["id"], target)
            self.assertIn(target, h.env.authority_backend.documents)
            h.env.authority_backend.documents.pop(target)
            raise RuntimeError("injected interruption after apply and physical removal")

        with patch.object(h.env.authority, "remember",
                          side_effect=apply_remove_then_interrupt):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertNotIn(target, h.env.authority_backend.documents)
        effect = h.env.aggregate.get("proposaleffect-" + add["proposal_id"])
        self.assertEqual(effect["payload"]["state"], "dispatched")
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
        before_candidates = copy.deepcopy(h.env.candidate_backend.documents)
        before_audit = h.env.audit.read()
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        for when in (None, expires + timedelta(seconds=1)):
            context = (nullcontext() if when is None else
                       patch("palimpsest.opensearch_proposal_review._utcnow", return_value=when))
            with context, AuthorityTrace(h.env.authority_backend) as trace:
                retry = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
            self.assertTrue(retry.get("isError"), retry)
            self.assertTrue(retry["content"][0]["text"].endswith("conflict"), retry)
            self.assertEqual(trace.mutations(), [])
            self.assertEqual(trace.target_or_bulk(target), [])
            self.assertNotIn(target, h.env.authority_backend.documents)
            self.assertEqual(h.env.candidate_backend.documents, before_candidates)
            self.assertEqual(h.env.audit.read(), before_audit)
        self.assertFalse([e for e in h.decide_events() if e["outcome"] == "confirmed"])

    def test_after_dispatch_failure_without_target_write_fails_closed_for_all_operations(self):
        for operation in ("add", "edit", "forget"):
            with self.subTest(operation=operation), _Harness(self) as h:
                target = None
                if operation == "add":
                    proposal = h.submit("add", "Dispatched add failure.", "dispatched-add",
                                        content="Synthetic dispatched add fact.",
                                        source="hermes-builtin:memory", category="general")
                    method = "remember"
                else:
                    created = h.env.authority.remember(
                        "Synthetic existing target fact.", "hermes-builtin:memory", "general")
                    target = created["id"]
                    if operation == "edit":
                        proposal = h.submit("edit", "Dispatched edit failure.",
                                            "dispatched-edit", target=target,
                                            expected_revision=1,
                                            content="Synthetic dispatched edit fact.",
                                            source="hermes-builtin:memory")
                        method = "correct"
                    else:
                        proposal = h.submit("forget", "Dispatched forget failure.",
                                            "dispatched-forget", target=target,
                                            expected_revision=1)
                        method = "forget"
                preview = h.preview(proposal["proposal_id"])
                args = h.decision_args(proposal, preview, f"dispatched-{operation}-decide")
                if target is None:
                    target = preview["target"]
                before_authority = copy.deepcopy(h.env.authority_backend.documents)
                with patch.object(h.env.authority, method,
                                  side_effect=RuntimeError("injected after durable dispatch")):
                    failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
                self.assertTrue(failed.get("isError"), failed)
                self.assertEqual(
                    h.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
                    ["payload"]["state"], "dispatched")
                self.assertEqual(h.env.aggregate.get(proposal["proposal_id"])["status"], "pending")
                self.assertEqual(h.env.authority_backend.documents, before_authority)
                with AuthorityTrace(h.env.authority_backend) as trace:
                    retry = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
                self.assertTrue(retry.get("isError"), retry)
                self.assertTrue(retry["content"][0]["text"].endswith("conflict"), retry)
                self.assertEqual(trace.mutations(), [])
                self.assertEqual(trace.target_or_bulk(target), [])
                self.assertEqual(h.env.authority_backend.documents, before_authority)
                self.assertEqual(
                    h.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
                    ["payload"]["state"], "dispatched")
                self.assertEqual(h.env.aggregate.get(proposal["proposal_id"])["status"], "pending")

    def test_reject_crash_after_claim_recovers_without_memory_effects(self):
        h = self.h
        add = h.submit("add", "Reject crash-after-claim.", "rjc-add",
                       content="Synthetic reject crash-after-claim fact.",
                       source="hermes-builtin:memory", category="general")
        preview = h.preview(add["proposal_id"], "reject", token="reviewer_two")
        args = h.decision_args(add, preview, "rjc-decide", decision="reject")

        def crash_review(*a, **kw):
            raise RuntimeError("simulated crash after reject claim before review")

        with patch.object(h.env.aggregate, "review", side_effect=crash_review):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer_two"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertEqual(h.claim(add["proposal_id"])["payload"]["decision"], "reject")
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
        self.assertEqual(h.env.authority_backend.documents, {})
        h.refused("memory_proposal_decide", {**args, "request_id": "rjc-blind"},
                  h.env.tokens["reviewer_two"], "conflict")
        self.assertEqual(h.env.authority_backend.documents, {})
        recovered = h.ok("memory_proposal_decide", args, h.env.tokens["reviewer_two"])
        self.assertEqual((recovered["status"], recovered["decision"]), ("rejected", "rejected"))
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "reviewed")
        receipt = h.ok("memory_proposal_receipt", {
            "proposal_id": add["proposal_id"], "request_id": "rjc-decide",
        }, h.env.tokens["receipt"])["receipt"]
        self.assertEqual(receipt["decision"], "rejected")
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 1)

    def test_reconciliation_refuses_mismatched_applied_state(self):
        h = self.h
        add = h.submit("add", "Mismatch reconciliation probe.", "mismatch-add",
                       content="Synthetic mismatch original fact.",
                       source="hermes-builtin:memory", category="general")
        preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, preview, "mismatch-decide")
        original_review = h.env.aggregate.review
        crash_once = {"count": 0}

        def crash_review(*a, **kw):
            crash_once["count"] += 1
            if crash_once["count"] == 1:
                raise RuntimeError("simulated crash after apply")
            return original_review(*a, **kw)

        with patch.object(h.env.aggregate, "review", side_effect=crash_review):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        target = preview["target"]
        self.assertEqual(h.env.authority_backend.documents[target]["_source"]["content"],
                         "Synthetic mismatch original fact.")
        # An unrelated writer moves the target; the exact-identity reconciliation
        # must refuse instead of treating it as this proposal's applied effect.
        h.env.authority.correct(target, "Unrelated writer changed the target.",
                                "hermes-builtin:memory", 1, actor="other")
        h.refused("memory_proposal_decide", args, h.env.tokens["reviewer"], "conflict")
        row = h.env.authority_backend.documents[target]["_source"]
        self.assertEqual((row["revision"], row["content"]),
                         (2, "Unrelated writer changed the target."))
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
        self.assertEqual(len(h.env.authority_backend.documents), 1)

    def test_pre_expiry_durable_decision_finishes_after_expiry_without_fresh_decision_or_duplicate(self):
        h = self.h
        # Approve durable winning decision committed before expiry, apply never
        # happened; the decision may finish after expiry exactly once.
        add = h.submit("add", "Pre-expiry durable claim.", "expired-claim-add",
                       content="Synthetic durable pre-expiry fact.",
                       source="hermes-builtin:memory", category="general")
        preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, preview, "expired-claim-decide")
        with self._interrupt_before_dispatch(add["proposal_id"]):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(
            h.env.aggregate.get("proposaleffect-" + add["proposal_id"])["payload"]["state"],
            "reserved")
        claim = h.claim(add["proposal_id"])
        self.assertEqual(claim["payload"]["decision"], "approve")
        self.assertEqual(claim["payload"]["preview_expires_at"], preview["expires_at"])
        self.assertLess(claim["payload"]["decision_committed_at"],
                        claim["payload"]["preview_expires_at"])
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(seconds=1)):
            # The old post-claim time read no longer revokes a decision whose
            # immutable durable commit proof is strictly before expiry.
            approved = h.ok("memory_proposal_decide", args, h.env.tokens["reviewer"])
            self.assertEqual((approved["status"], approved["revision"]), ("approved", 1))
            self.assertEqual(h.env.authority_backend.documents[preview["target"]]["_source"]["content"],
                             "Synthetic durable pre-expiry fact.")
            self.assertEqual(h.claim(add["proposal_id"])["payload"], claim["payload"])
            receipt = h.ok("memory_proposal_receipt", {
                "proposal_id": add["proposal_id"], "request_id": "expired-claim-decide",
            }, h.env.tokens["receipt"])["receipt"]
            self.assertEqual((receipt["decision"], receipt["resulting_revision"]), ("approved", 1))
            # No new decision or replacement preview may change the winner or
            # duplicate the effect after expiry.
            h.refused("memory_proposal_preview", {"proposal_id": add["proposal_id"]},
                      h.env.tokens["reviewer_two"], "conflict")
            h.refused("memory_proposal_preview", {"proposal_id": add["proposal_id"], "decision": "reject"},
                      h.env.tokens["reviewer_two"], "conflict")
            h.refused("memory_proposal_decide", {**args, "request_id": "expired-claim-fresh"},
                      h.env.tokens["reviewer_two"], "conflict")
        self.assertEqual(len(h.env.authority_backend.documents), 1)
        self.assertEqual(h.claim(add["proposal_id"])["payload"], claim["payload"])
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 1)

        # Applied effect committed before proposal review; post-expiry exact
        # retry reconciles read-only (zero authority writes) and commits receipt.
        add2 = h.submit("add", "Pre-expiry applied orphan.", "expired-applied-add",
                        content="Synthetic applied pre-expiry fact.",
                        source="hermes-builtin:memory", category="general")
        preview2 = h.preview(add2["proposal_id"])
        args2 = h.decision_args(add2, preview2, "expired-applied-decide")
        original_review = h.env.aggregate.review
        crash_once = {"count": 0}

        def crash_review(*a, **kw):
            crash_once["count"] += 1
            if crash_once["count"] == 1:
                raise RuntimeError("simulated crash after apply")
            return original_review(*a, **kw)

        with patch.object(h.env.aggregate, "review", side_effect=crash_review):
            failed = h.rpc("memory_proposal_decide", args2, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        target2 = preview2["target"]
        self.assertEqual(len(h.env.authority_backend.documents), 2)
        self.assertEqual(h.env.authority_backend.documents[target2]["_source"]["revision"], 1)
        expires2 = datetime.fromisoformat(preview2["expires_at"].replace("Z", "+00:00"))
        trace = AuthorityTrace(h.env.authority_backend)
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires2 + timedelta(seconds=1)), trace:
            replay = h.ok("memory_proposal_decide", args2, h.env.tokens["reviewer"])
            self.assertEqual((replay["status"], replay["revision"]), ("approved", 1))
            self.assertEqual(trace.mutations(), [])
            self.assertEqual(trace.target_or_bulk(target2), [])
            receipt2 = h.ok("memory_proposal_receipt", {
                "proposal_id": add2["proposal_id"], "request_id": "expired-applied-decide",
            }, h.env.tokens["receipt"])["receipt"]
            self.assertEqual(receipt2["decision"], "approved")
            self.assertEqual(len(h.env.authority_backend.documents), 2)
            self.assertEqual(h.env.authority_backend.documents[target2]["_source"]["revision"], 1)
            h.refused("memory_proposal_preview", {"proposal_id": add2["proposal_id"]},
                      h.env.tokens["reviewer_two"], "conflict")
            h.refused("memory_proposal_decide", {**args2, "request_id": "expired-applied-fresh"},
                      h.env.tokens["reviewer_two"], "conflict")
        self.assertEqual(h.env.aggregate.get(add2["proposal_id"])["status"], "reviewed")
        self.assertEqual(h.env.authority_backend.documents[target2]["_source"]["revision"], 1)

        # Pre-expiry durable rejection resumes after expiry without any memory
        # effect or a replacement decision.
        add3 = h.submit("add", "Pre-expiry rejected decision.", "expired-reject-add",
                        content="Synthetic pre-expiry reject fact.",
                        source="hermes-builtin:memory", category="general")
        preview3 = h.preview(add3["proposal_id"], "reject", token="reviewer_two")
        args3 = h.decision_args(add3, preview3, "expired-reject-decide", decision="reject")
        original_review = h.env.aggregate.review
        crash_once = {"count": 0}

        def crash_review_reject(*a, **kw):
            crash_once["count"] += 1
            if crash_once["count"] == 1:
                raise RuntimeError("simulated crash after reject decision commit")
            return original_review(*a, **kw)

        with patch.object(h.env.aggregate, "review", side_effect=crash_review_reject):
            failed = h.rpc("memory_proposal_decide", args3, h.env.tokens["reviewer_two"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertEqual(h.claim(add3["proposal_id"])["payload"]["decision"], "reject")
        self.assertEqual(h.env.aggregate.get(add3["proposal_id"])["status"], "pending")
        expires3 = datetime.fromisoformat(preview3["expires_at"].replace("Z", "+00:00"))
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires3 + timedelta(seconds=1)):
            recovered = h.ok("memory_proposal_decide", args3, h.env.tokens["reviewer_two"])
            self.assertEqual((recovered["status"], recovered["decision"]), ("rejected", "rejected"))
            h.refused("memory_proposal_preview", {"proposal_id": add3["proposal_id"]},
                      h.env.tokens["reviewer"], "conflict")
            h.refused("memory_proposal_decide", {**args3, "request_id": "expired-reject-fresh"},
                      h.env.tokens["reviewer"], "conflict")
        self.assertEqual(h.env.authority_backend.documents[target2]["_source"]["revision"], 1)
        self.assertEqual(len(h.env.authority_backend.documents), 2)
        confirmed = [e for e in h.decide_events() if e["outcome"] == "confirmed"]
        self.assertEqual(len(confirmed), 3)

    def test_pause_before_decision_commit_at_reservation_or_equality_fails_closed(self):
        h = self.h
        add = h.submit("add", "Reservation expiry policy.", "reserve-expiry-add",
                       content="Synthetic reservation expiry fact.",
                       source="hermes-builtin:memory", category="general")
        preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, preview, "reserve-expiry-decide")
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        original_claim = h.env.registry.claim_protected_review_decision
        held, release = threading.Event(), threading.Event()

        def hold_after_reservation(principal, capability, *, decision_id, now=None):
            claim = original_claim(principal, capability, decision_id=decision_id, now=now)
            held.set()
            self.assertTrue(release.wait(15), "paused reservation timed out")
            return claim

        clock = {"now": expires - timedelta(seconds=10)}
        with patch.object(h.env.registry, "claim_protected_review_decision",
                          side_effect=hold_after_reservation), \
                patch("palimpsest.opensearch_proposal_review._utcnow",
                      side_effect=lambda: clock["now"]), \
                ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(h.rpc, "memory_proposal_decide", args,
                                  h.env.tokens["reviewer"])
            self.assertTrue(held.wait(10), "credential reservation did not happen")
            # The credential CAS is a reservation/lock, not the durable decision.
            self.assertTrue(h.claim_absent(add["proposal_id"]))
            clock["now"] = expires + timedelta(seconds=1)
            release.set()
            result = pending.result(timeout=15)
        self.assertTrue(result.get("isError"), result)
        self.assertIn("conflict", result["content"][0]["text"])
        self.assertTrue(h.claim_absent(add["proposal_id"]))
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 0)

        # Equality at the deadline is also refused: no decision at expires_at.
        with patch("palimpsest.opensearch_proposal_review._utcnow", return_value=expires):
            h.refused("memory_proposal_decide", args, h.env.tokens["reviewer"], "conflict")
        self.assertTrue(h.claim_absent(add["proposal_id"]))
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 0)

    def test_pause_after_decision_commit_finishes_after_expiry_exactly_once(self):
        h = self.h
        add = h.submit("add", "Post-decision expiry policy.", "post-decision-add",
                       content="Synthetic post-decision expiry fact.",
                       source="hermes-builtin:memory", category="general")
        preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, preview, "post-decision-decide")
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        original = proposals._reconcile_or_apply
        held, release = threading.Event(), threading.Event()

        def pause(*a, **kw):
            held.set()
            self.assertTrue(release.wait(15), "paused apply timed out")
            return original(*a, **kw)

        with patch("palimpsest.opensearch_proposal_review._reconcile_or_apply",
                   side_effect=pause), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(h.rpc, "memory_proposal_decide", args,
                                  h.env.tokens["reviewer"])
            self.assertTrue(held.wait(10), "decision did not reach post-commit pause")
            claim = h.claim(add["proposal_id"])
            self.assertEqual(claim["payload"]["decision"], "approve")
            self.assertEqual(claim["payload"]["preview_expires_at"], preview["expires_at"])
            self.assertLess(claim["payload"]["decision_committed_at"],
                            claim["payload"]["preview_expires_at"])
            self.assertEqual(h.env.authority_backend.documents, {})
            with patch("palimpsest.opensearch_proposal_review._utcnow",
                       return_value=expires + timedelta(seconds=1)):
                release.set()
                result = pending.result(timeout=15)
        self.assertFalse(result.get("isError"), result)
        approved = result["structuredContent"]
        self.assertEqual((approved["status"], approved["revision"]), ("approved", 1))
        self.assertEqual(len(h.env.authority_backend.documents), 1)
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 1)
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(seconds=1)):
            receipt = h.ok("memory_proposal_receipt", {
                "proposal_id": add["proposal_id"], "request_id": "post-decision-decide",
            }, h.env.tokens["receipt"])["receipt"]
            self.assertEqual((receipt["decision"], receipt["resulting_revision"]), ("approved", 1))
            # A post-expiry decision retry is still refused; finish was once.
            h.refused("memory_proposal_decide", args, h.env.tokens["reviewer"], "conflict")
        self.assertEqual(len(h.env.authority_backend.documents), 1)
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 1)

    def test_pause_before_storage_commit_across_expiry_fails_closed_without_claim(self):
        h = self.h
        cases = (
            ("aggregate_create", "after"),
            ("storage_commit", "after"),
            ("storage_commit", "equality"),
        )
        for pause_at, boundary in cases:
            with self.subTest(pause_at=pause_at, boundary=boundary):
                with _Harness(self) as h:
                    label = f"{pause_at}-{boundary}"
                    add = h.submit("add", f"Pre-create pause {label}.",
                                   f"precreate-{label}-submit",
                                   content=f"Synthetic pre-create {label} fact.",
                                   source="hermes-builtin:memory", category="general")
                    preview = h.preview(add["proposal_id"])
                    args = h.decision_args(add, preview, f"precreate-{label}-decide")
                    expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
                    held, release = threading.Event(), threading.Event()
                    clock = {"now": expires - timedelta(seconds=10)}

                    if pause_at == "aggregate_create":
                        original = h.env.aggregate.create
                        def pause(resource_id, *a, **kw):
                            if resource_id.startswith("proposalclaim-"):
                                held.set()
                                self.assertTrue(release.wait(15), "pre-create pause timed out")
                            return original(resource_id, *a, **kw)
                        patch_target = patch.object(h.env.aggregate, "create", side_effect=pause)
                    else:
                        original = h.env.candidate_backend._request
                        def pause(method, path, body=None, **kw):
                            payload = body.get("payload") if isinstance(body, dict) else None
                            if (method == "PUT" and str(path).startswith("/_create/")
                                    and isinstance(payload, dict)
                                    and payload.get("kind") == "memory_proposal_decision_claim"):
                                held.set()
                                self.assertTrue(release.wait(15), "storage commit pause timed out")
                            return original(method, path, body, **kw)
                        patch_target = patch.object(h.env.candidate_backend, "_request", side_effect=pause)

                    with patch_target, patch("palimpsest.opensearch_proposal_review._utcnow",
                                             side_effect=lambda: clock["now"]), \
                            ThreadPoolExecutor(max_workers=1) as pool:
                        pending = pool.submit(h.rpc, "memory_proposal_decide", args,
                                              h.env.tokens["reviewer"])
                        self.assertTrue(held.wait(10), "decision did not reach pre-create pause")
                        self.assertTrue(h.claim_absent(add["proposal_id"]))
                        clock["now"] = (expires if boundary == "equality"
                                        else expires + timedelta(seconds=1))
                        release.set()
                        result = pending.result(timeout=15)
                    self.assertTrue(result.get("isError"), result)
                    self.assertIn("conflict", result["content"][0]["text"])
                    # The create may have committed provisionally after the
                    # deadline; it must never be sealed or authorize effects.
                    self.assertTrue(h.claim_is_provisional_or_absent(add["proposal_id"]))
                    self.assertEqual(h.env.authority_backend.documents, {})
                    self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
                    self.assertEqual(len([e for e in h.decide_events()
                                          if e["outcome"] == "confirmed"]), 0)
                    # Equality at the exact deadline is also refused.
                    with patch("palimpsest.opensearch_proposal_review._utcnow",
                               return_value=expires):
                        h.refused("memory_proposal_decide", args, h.env.tokens["reviewer"],
                                  "conflict")
                    self.assertTrue(h.claim_is_provisional_or_absent(add["proposal_id"]))
                    self.assertEqual(h.env.authority_backend.documents, {})

    def test_storage_commit_proof_is_required_and_binds_commit_timestamp(self):
        h = self.h
        # A durable claim sealed before expiry carries an authority-observed,
        # attested proof; losing or forging it must not let presence or a
        # client timestamp approve.
        add = h.submit("add", "Proof-required claim.", "proof-required-submit",
                       content="Synthetic proof-required fact.",
                       source="hermes-builtin:memory", category="general")
        preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, preview, "proof-required-decide")
        with patch.object(h.env.authority, "remember",
                          side_effect=RuntimeError("simulated crash after decision commit")):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        claim_id = "proposalclaim-" + add["proposal_id"]
        claim = h.claim(add["proposal_id"])
        proof = claim["payload"]["commit_boundary_proof"]
        self.assertEqual(proof["version"], "palimpsest-authority-ack-evidence-v1")
        self.assertEqual(proof["committed_at"], claim["payload"]["decision_committed_at"])
        self.assertGreaterEqual(proof["claim_seq_no"], 0)
        self.assertEqual(proof["claim_revision"], 1)
        # Remove the proof from the persisted claim to simulate a provisional or
        # legacy claim; presence and a client timestamp alone must fail closed.
        doc_id = h.env.aggregate._doc_id(claim_id)
        stored = h.env.candidate_backend.documents[doc_id]["_source"]["payload"]
        kept = stored.pop("commit_boundary_proof")
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(seconds=1)):
            h.refused("memory_proposal_decide", args, h.env.tokens["reviewer"], "conflict")
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
        # Re-adding a syntactically valid but forged proof must also fail
        # closed; only the attested authority observation is trusted.
        forged = dict(kept)
        forged["attestation"] = "0" * 64
        stored["commit_boundary_proof"] = forged
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(seconds=1)):
            h.refused("memory_proposal_decide", args, h.env.tokens["reviewer"], "conflict")
        self.assertEqual(h.env.authority_backend.documents, {})
        stored["commit_boundary_proof"] = kept

        # Lost decision claim acknowledgement: the create may have committed
        # provisionally, but there is no observed pre-expiry ack and therefore
        # no seal/evidence.  A fresh retry after expiry must not apply anything.
        unproven = h.submit("add", "Lost claim ack.", "lost-claim-ack-submit",
                            content="Synthetic lost claim ack fact.",
                            source="hermes-builtin:memory", category="general")
        preview_u = h.preview(unproven["proposal_id"])
        args_u = h.decision_args(unproven, preview_u, "lost-claim-ack-decide")
        original_request = h.env.candidate_backend._request
        lost = {"done": False}
        def lose_ack(method, path, body=None, **kw):
            response = original_request(method, path, body, **kw)
            payload = body.get("payload") if isinstance(body, dict) else None
            if (not lost["done"] and method == "PUT" and str(path).startswith("/_create/")
                    and isinstance(payload, dict)
                    and payload.get("kind") == "memory_proposal_decision_claim"):
                lost["done"] = True
                raise RuntimeError("decision claim acknowledgement lost")
            return response
        with patch.object(h.env.candidate_backend, "_request", side_effect=lose_ack):
            failed = h.rpc("memory_proposal_decide", args_u, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertTrue(lost["done"])
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertTrue(h.claim_is_provisional_or_absent(unproven["proposal_id"]))
        expires_u = datetime.fromisoformat(preview_u["expires_at"].replace("Z", "+00:00"))
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires_u + timedelta(seconds=1)):
            h.refused("memory_proposal_decide", args_u, h.env.tokens["reviewer"], "conflict")
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(len([e for e in h.decide_events()
                              if e["outcome"] == "confirmed"]), 0)

        # Lost seal acknowledgement after the pre-expiry observation: the
        # observed decision was irrevocably committed and sealed before expiry,
        # so a fresh process after expiry completes it exactly once.
        proven = h.submit("add", "Lost seal ack claim.", "lost-ack-submit",
                          content="Synthetic lost-ack fact.",
                          source="hermes-builtin:memory", category="general")
        preview2 = h.preview(proven["proposal_id"])
        args2 = h.decision_args(proven, preview2, "lost-ack-decide")
        original_update = h.env.aggregate.update
        lost_seal = {"done": False}
        def lose_seal_ack(*a, **kw):
            response = original_update(*a, **kw)
            if (not lost_seal["done"]
                    and str(kw.get("request_id", "")).startswith("proposal-claim-proof:")):
                lost_seal["done"] = True
                raise RuntimeError("seal acknowledgement lost")
            return response
        with patch.object(h.env.aggregate, "update", side_effect=lose_seal_ack):
            failed = h.rpc("memory_proposal_decide", args2, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertTrue(lost_seal["done"])
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(h.claim(proven["proposal_id"])["revision"], 2)
        self.assertTrue(h.claim(proven["proposal_id"])["payload"]["commit_boundary_proof"])
        expires2 = datetime.fromisoformat(preview2["expires_at"].replace("Z", "+00:00"))
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires2 + timedelta(seconds=1)):
            recovered = h.ok("memory_proposal_decide", args2, h.env.tokens["reviewer"])
        self.assertEqual((recovered["status"], recovered["revision"]), ("approved", 1))
        self.assertEqual(len(h.env.authority_backend.documents), 1)
        self.assertEqual(len([e for e in h.decide_events()
                              if e["outcome"] == "confirmed"]), 1)

    def test_external_public_data_proof_forgery_fails_closed_without_storage_credential(self):
        import hashlib
        import hmac

        def prepare_lost_claim(h):
            add = h.submit('add', 'Synthetic forged proof', 'forge-submit',
                           content='Synthetic only', source='hermes-builtin:memory',
                           category='general')
            preview = h.preview(add['proposal_id'])
            args = h.decision_args(add, preview, 'forge-decide')
            backend = h.env.candidate_backend
            self.assertIsNone(getattr(backend, '_authorization', None))
            original = backend._request

            def lost(method, path, body=None, **kw):
                result = original(method, path, body, **kw)
                payload = body.get('payload') if isinstance(body, dict) else None
                if (method == 'PUT' and str(path).startswith('/_create/')
                        and isinstance(payload, dict)
                        and payload.get('kind') == 'memory_proposal_decision_claim'):
                    raise RuntimeError('lost claim ack')
                return result

            with patch.object(backend, '_request', side_effect=lost):
                failed = h.rpc('memory_proposal_decide', args, h.env.tokens['reviewer'])
            self.assertTrue(failed.get('isError'), failed)
            self.assertTrue(h.claim_is_provisional_or_absent(add['proposal_id']))
            return add, preview, args

        def public_proof(h, add, preview, row, meta, *, key_id=None):
            payload = row['payload']
            material = ['palimpsest-authority-ack-evidence-key-v1',
                        h.env.aggregate.namespace, h.env.aggregate.workspace,
                        h.env.aggregate.backend.index, *h.env.aggregate._pin]
            key = hashlib.sha256(json.dumps(
                material, ensure_ascii=True, separators=(',', ':')).encode('ascii')).digest()
            proof = {
                'version': 'palimpsest-authority-ack-evidence-v1',
                'committed_at': row['created_at'],
                'deadline_at': preview['expires_at'],
                'resource_id': 'proposalclaim-' + add['proposal_id'],
                'commit_request_id': 'proposal-claim:' + add['proposal_id'],
                'claim_payload_sha256': proposals._digest(payload),
                'claim_revision': 1,
                'claim_seq_no': meta['seq_no'],
                'claim_primary_term': meta['primary_term'],
                'decision': payload['decision'],
                'review_envelope_sha256': payload['review_envelope_sha256'],
                'request_id': payload['request_id'],
                'request_started_at': row['created_at'],
            }
            if key_id is not None:
                proof['evidence_key_id'] = key_id
            message = json.dumps(
                ['palimpsest-authority-ack-evidence-v1', proof], sort_keys=True,
                ensure_ascii=True, separators=(',', ':')).encode('ascii')
            proof['attestation'] = hmac.new(key, message, hashlib.sha256).hexdigest()
            return proof

        for case in ('missing_key_id', 'observed_key_id_wrong_mac', 'wrong_key_id'):
            with self.subTest(case=case), _Harness(self) as h:
                add, preview, args = prepare_lost_claim(h)
                rid = 'proposalclaim-' + add['proposal_id']
                row, meta = h.env.aggregate.get_versioned(rid)
                key_id = None
                if case != 'missing_key_id':
                    key_id = (h.env.aggregate.commit_evidence_key_id()
                              if case == 'observed_key_id_wrong_mac' else 'f' * 64)
                proof = public_proof(h, add, preview, row, meta, key_id=key_id)
                self.assertFalse(h.env.aggregate.verify_commit_evidence_attestation(proof))
                h.env.aggregate.update(
                    rid, expected_revision=1,
                    changes={'decision_committed_at': row['created_at'],
                             'commit_boundary_proof': proof},
                    request_id='proposal-claim-proof:' + add['proposal_id'])
                expires = datetime.fromisoformat(preview['expires_at'].replace('Z', '+00:00'))
                with patch('palimpsest.opensearch_proposal_review._utcnow',
                           return_value=expires + timedelta(seconds=1)):
                    out = h.rpc('memory_proposal_decide', args, h.env.tokens['reviewer'])
                self.assertTrue(out.get('isError'), out)
                expected = ('protected_review_unavailable' if case == 'wrong_key_id'
                            else 'conflict')
                self.assertTrue(out['content'][0]['text'].endswith(expected), out)
                self.assertEqual(h.env.authority_backend.documents, {})
                self.assertEqual(h.env.aggregate.get(add['proposal_id'])['status'], 'pending')
                self.assertEqual(len([e for e in h.decide_events()
                                      if e['outcome'] == 'confirmed']), 0)

    def test_missing_or_wrong_evidence_key_fails_closed_and_reports_unavailable(self):
        # Missing key before any preview: no preview, claim, or effect is created.
        with _Harness(self, evidence_key=None) as h:
            add = h.submit('add', 'Missing key preview.', 'missing-key-submit',
                           content='Synthetic missing key fact.',
                           source='hermes-builtin:memory', category='general')
            refused = h.rpc('memory_proposal_preview',
                            {'proposal_id': add['proposal_id'], 'decision': 'approve'},
                            h.env.tokens['reviewer'])
            self.assertTrue(refused.get('isError'), refused)
            self.assertTrue(refused['content'][0]['text'].endswith(
                'protected_review_unavailable'), refused)
            self.assertEqual(h.env.authority_backend.documents, {})
            self.assertTrue(h.claim_absent(add['proposal_id']))

        # Key loss after a legitimate preview: decide fails unavailable before claim.
        with _Harness(self) as h:
            add = h.submit('add', 'Lost key decide.', 'lost-key-submit',
                           content='Synthetic lost key fact.',
                           source='hermes-builtin:memory', category='general')
            preview = h.preview(add['proposal_id'])
            args = h.decision_args(add, preview, 'lost-key-decide')
            before = h.env.report()
            h.env.aggregate._evidence_secret = None
            lost = h.rpc('memory_proposal_decide', args, h.env.tokens['reviewer'])
            self.assertTrue(lost.get('isError'), lost)
            self.assertTrue(lost['content'][0]['text'].endswith(
                'protected_review_unavailable'), lost)
            self.assertTrue(h.claim_absent(add['proposal_id']))
            self.assertEqual(h.env.authority_backend.documents, {})
            self.assertEqual(h.env.aggregate.get(add['proposal_id'])['status'], 'pending')
            self.assertEqual(h.env.report(), before)

        # A claim sealed under the provisioned key is durable and recoverable;
        # switching to a wrong key reports unavailable and makes no effect.
        with _Harness(self) as h:
            add = h.submit('add', 'Wrong key recovery.', 'wrong-key-submit',
                           content='Synthetic wrong key fact.',
                           source='hermes-builtin:memory', category='general')
            preview = h.preview(add['proposal_id'])
            args = h.decision_args(add, preview, 'wrong-key-decide')
            original_update = h.env.aggregate.update
            lost_seal = {'done': False}

            def lose_seal_ack(*a, **kw):
                response = original_update(*a, **kw)
                if (not lost_seal['done']
                        and str(kw.get('request_id', '')).startswith('proposal-claim-proof:')):
                    lost_seal['done'] = True
                    raise RuntimeError('seal acknowledgement lost')
                return response

            with patch.object(h.env.aggregate, 'update', side_effect=lose_seal_ack):
                failed = h.rpc('memory_proposal_decide', args, h.env.tokens['reviewer'])
            self.assertTrue(failed.get('isError'), failed)
            self.assertTrue(lost_seal['done'])
            self.assertEqual(h.env.authority_backend.documents, {})
            self.assertEqual(h.claim(add['proposal_id'])['revision'], 2)
            correct_key = h.env.aggregate._evidence_secret
            import hashlib
            wrong_key = hashlib.sha256(b'synthetic-wrong-recovery-key').digest()
            h.env.aggregate._evidence_secret = wrong_key
            expires = datetime.fromisoformat(preview['expires_at'].replace('Z', '+00:00'))
            with patch('palimpsest.opensearch_proposal_review._utcnow',
                       return_value=expires + timedelta(seconds=1)):
                wrong = h.rpc('memory_proposal_decide', args, h.env.tokens['reviewer'])
            self.assertTrue(wrong.get('isError'), wrong)
            self.assertTrue(wrong['content'][0]['text'].endswith(
                'protected_review_unavailable'), wrong)
            self.assertEqual(h.env.authority_backend.documents, {})
            h.env.aggregate._evidence_secret = correct_key
            with patch('palimpsest.opensearch_proposal_review._utcnow',
                       return_value=expires + timedelta(seconds=1)):
                recovered = h.ok('memory_proposal_decide', args, h.env.tokens['reviewer'])
            self.assertEqual((recovered['status'], recovered['revision']), ('approved', 1))
            self.assertEqual(len(h.env.authority_backend.documents), 1)

    def test_clock_rollback_or_skew_during_commit_observation_fails_closed(self):
        for label in ("wall_rollback", "wall_skew", "monotonic_rollback",
                      "pre_existing_rollback"):
            with self.subTest(label=label), _Harness(self) as sub:
                add = sub.submit("add", f"Clock {label} claim.", f"clock-{label}-submit",
                                 content=f"Synthetic clock {label} fact.",
                                 source="hermes-builtin:memory", category="general")
                preview = sub.preview(add["proposal_id"])
                args = sub.decision_args(add, preview, f"clock-{label}-decide")
                expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
                base = expires - timedelta(seconds=10)
                if label == "pre_existing_rollback":
                    base = expires - timedelta(days=365)
                clock = {"now": base}
                original_create = sub.env.aggregate.create

                def mutate_after_commit(resource_id, *a, **kw):
                    result = original_create(resource_id, *a, **kw)
                    if resource_id.startswith("proposalclaim-"):
                        if label == "wall_rollback":
                            clock["now"] = base - timedelta(seconds=5)
                        elif label == "wall_skew":
                            clock["now"] = base + timedelta(seconds=30)
                    return result

                patches = [
                    patch("palimpsest.opensearch_proposal_review._utcnow",
                          side_effect=lambda: clock["now"]),
                    patch.object(sub.env.aggregate, "create",
                                 side_effect=mutate_after_commit),
                ]
                if label == "monotonic_rollback":
                    patches.append(patch(
                        "palimpsest.opensearch_proposal_review._monotonic",
                        side_effect=[100.0, 99.0]))
                with patches[0], patches[1], (
                        patches[2] if len(patches) > 2 else nullcontext()):
                    result = sub.rpc("memory_proposal_decide", args,
                                     sub.env.tokens["reviewer"])
                self.assertTrue(result.get("isError"), result)
                self.assertIn("conflict", result["content"][0]["text"])
                self.assertTrue(sub.claim_is_provisional_or_absent(add["proposal_id"]))
                self.assertEqual(sub.env.authority_backend.documents, {})

    def test_decision_claim_without_pre_expiry_proof_fails_closed(self):
        h = self.h
        add = h.submit("add", "Unprovable claim expiry.", "unprovable-claim-add",
                       content="Synthetic unprovable claim fact.",
                       source="hermes-builtin:memory", category="general")
        preview = h.preview(add["proposal_id"])
        args = h.decision_args(add, preview, "unprovable-claim-decide")
        with patch.object(h.env.authority, "remember",
                          side_effect=RuntimeError("simulated crash after decision commit")):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        claim_id = "proposalclaim-" + add["proposal_id"]
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        # Tamper the persisted proof time to equality at the deadline: not
        # provable as strictly pre-expiry, so fail closed without applying.
        doc_id = h.env.aggregate._doc_id(claim_id)
        row = h.env.candidate_backend.documents[doc_id]["_source"]
        row["payload"]["commit_boundary_proof"]["committed_at"] = preview["expires_at"]
        row["payload"]["decision_committed_at"] = preview["expires_at"]
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(seconds=1)):
            h.refused("memory_proposal_decide", args, h.env.tokens["reviewer"], "conflict")
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(h.env.aggregate.get(add["proposal_id"])["status"], "pending")
        self.assertEqual(len([e for e in h.decide_events() if e["outcome"] == "confirmed"]), 0)

        # A provisional revision-1 claim with no proof at all (crash before
        # seal) also fails closed both in-window and after expiry.
        provisional = h.submit("add", "Provisional claim expiry.", "provisional-claim-add",
                               content="Synthetic provisional claim fact.",
                               source="hermes-builtin:memory", category="general")
        pview = h.preview(provisional["proposal_id"])
        pargs = h.decision_args(provisional, pview, "provisional-claim-decide")
        original_create = h.env.aggregate.create
        def crash_after_claim(resource_id, *a, **kw):
            result = original_create(resource_id, *a, **kw)
            if resource_id.startswith("proposalclaim-"):
                raise RuntimeError("simulated crash before seal")
            return result
        with patch.object(h.env.aggregate, "create", side_effect=crash_after_claim):
            failed = h.rpc("memory_proposal_decide", pargs, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertTrue(h.claim_is_provisional_or_absent(provisional["proposal_id"]))
        self.assertEqual(h.env.authority_backend.documents, {})
        h.refused("memory_proposal_decide", pargs, h.env.tokens["reviewer"], "conflict")
        p_expires = datetime.fromisoformat(pview["expires_at"].replace("Z", "+00:00"))
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=p_expires + timedelta(seconds=1)):
            h.refused("memory_proposal_decide", pargs, h.env.tokens["reviewer"], "conflict")
        self.assertEqual(h.env.authority_backend.documents, {})
        self.assertEqual(h.env.aggregate.get(provisional["proposal_id"])["status"], "pending")


if __name__ == "__main__":
    unittest.main()
