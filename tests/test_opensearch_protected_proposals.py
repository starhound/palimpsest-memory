"""Protected OpenSearch add/edit/forget proposal contract tests (offline).

Covers explicit proposal submission, exact preview/decision binding, actor and
scope from authentication, atomic reviewer revocation serialization, preview
expiry, replay, read-only post-expiry receipt lookup and refusal of direct or
alternate mutations.  Synthetic in-memory fixture only; no live endpoint.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from palimpsest.native_search_backends import WriteConflict

from adapters.opensearch_authority_mcp import create_authority_app
from adapters.opensearch_credential_integration import OpenSearchAuthorityCredentialAdapter
from palimpsest import opensearch_proposal_review as proposals
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_audit import OpenSearchAuditChain
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_protected_review import SearchFixture


class ProposalFixture(SearchFixture):
    """Protected fixture with the source-browse post_filter/aggregation subset."""

    def _search(self, body):
        hits = [copy.deepcopy(doc) for doc in self.documents.values()]
        query = body.get("query") if isinstance(body, dict) else None
        clauses = []
        if isinstance(query, dict):
            if "match_all" in query:
                clauses = []
            elif isinstance(query.get("bool"), dict):
                clauses = query["bool"].get("filter") or []
        for clause in clauses:
            if not isinstance(clause, dict):
                continue
            if "term" in clause:
                for field, value in clause["term"].items():
                    hits = [hit for hit in hits if hit["_source"].get(field) == value]
            elif "prefix" in clause:
                for field, value in clause["prefix"].items():
                    hits = [hit for hit in hits
                            if isinstance(hit["_source"].get(field), str)
                            and hit["_source"][field].startswith(value)]
            elif "terms" in clause:
                for field, values in clause["terms"].items():
                    hits = [hit for hit in hits if hit["_source"].get(field) in values]
        scope_count = len(hits)
        post_filter = body.get("post_filter") if isinstance(body, dict) else None
        if isinstance(post_filter, dict) and isinstance(post_filter.get("terms"), dict):
            for field, values in post_filter["terms"].items():
                hits = [hit for hit in hits if hit["_source"].get(field) in values]
        matched_count = len(hits)
        sort = body.get("sort") if isinstance(body, dict) else None
        if isinstance(sort, list) and sort:
            first = sort[0]
            if isinstance(first, dict) and "resource_id" in first:
                hits.sort(key=lambda hit: hit["_source"].get("resource_id", ""))
                after = body.get("search_after")
                if isinstance(after, list) and after:
                    hits = [hit for hit in hits if hit["_source"].get("resource_id", "") > after[0]]
                for hit in hits:
                    hit["sort"] = [hit["_source"].get("resource_id")]
            elif isinstance(first, dict) and "_id" in first:
                hits.sort(key=lambda hit: hit["_id"])
                after = body.get("search_after")
                if isinstance(after, list) and after:
                    hits = [hit for hit in hits if hit["_id"] > after[0]]
                for hit in hits:
                    hit["sort"] = [hit["_id"]]
        if isinstance(body, dict) and "from" in body:
            start = body["from"]
            hits = hits[start:start + body.get("size", len(hits))]
        elif isinstance(body, dict) and "size" in body:
            hits = hits[:body["size"]]
        response = {
            "timed_out": False, "terminated_early": False,
            "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
            "hits": {"hits": hits},
        }
        if isinstance(body, dict) and body.get("track_total_hits") is True:
            response["hits"]["total"] = {"relation": "eq", "value": matched_count}
        if isinstance(body, dict) and isinstance(body.get("aggs"), dict) and "scope" in body["aggs"]:
            response["aggregations"] = {"scope": {"doc_count": scope_count}}
        return response


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


# Deterministic synthetic test key; real deployments load an operator-owned
# private 32-byte key file and never derive it from public storage identity.
SYNTHETIC_PROPOSAL_EVIDENCE_KEY = hashlib.sha256(
    b"synthetic-protected-proposal-evidence-key-fixture-only").digest()


class ProposalEnvironment:
    def __init__(self, *, evidence_key=SYNTHETIC_PROPOSAL_EVIDENCE_KEY):
        self.namespace, self.workspace = "synthetic", "protected"
        self.evidence_key = evidence_key
        self.authority_backend = ProposalFixture("protected-authority", cluster="protected-cluster",
                                                index_uuid="authority-index")
        self.authority = OpenSearchAuthority(self.authority_backend, Embeddings(),
                                             self.namespace, self.workspace)
        self.authority.initialize()
        self.candidate_backend = SearchFixture("protected-candidates", cluster="protected-cluster",
                                               index_uuid="candidate-index")
        self.aggregate = OpenSearchAggregate(self.candidate_backend, self.namespace,
                                             self.workspace, evidence_key=evidence_key)
        self.aggregate.initialize()
        self.candidates = OpenSearchCandidateService(self.aggregate)
        self.credential_backend = SearchFixture("protected-credentials", cluster="protected-cluster",
                                                index_uuid="credential-index")
        self.registry = OpenSearchCredentialRegistry(self.credential_backend, self.namespace,
                                                     self.workspace, protected_review=True)
        self.registry.initialize()
        self.audit_backend = SearchFixture("protected-audit", cluster="protected-cluster",
                                           index_uuid="audit-index")
        self.audit = OpenSearchAuditChain(self.audit_backend, self.namespace, self.workspace)
        self.audit.initialize()
        self.records = {
            "reader": self.registry.provision("reader", "synthetic", self.workspace, role="agent"),
            "writer": self.registry.provision("writer", "synthetic", self.workspace, role="read-write"),
            "admin": self.registry.provision("admin", "synthetic", self.workspace, role="admin"),
            "proposer": self.registry.provision_protected(
                "proposer", "synthetic", self.workspace, "proposal_submit"),
            "proposer_two": self.registry.provision_protected(
                "proposer-two", "synthetic", self.workspace, "proposal_submit"),
            "reviewer": self.registry.provision_protected(
                "reviewer", "synthetic", self.workspace, "proposal_review"),
            "reviewer_two": self.registry.provision_protected(
                "reviewer-two", "synthetic", self.workspace, "proposal_review"),
            "receipt": self.registry.provision_protected(
                "receipt", "synthetic", self.workspace, "proposal_receipt"),
        }
        self.app = create_authority_app(
            self.authority, OpenSearchAuthorityCredentialAdapter(self.registry),
            candidate_service=self.candidates, audit_chain=self.audit,
            protected_review=True)

    @property
    def tokens(self):
        return {name: record["token"] for name, record in self.records.items()}

    def principal(self, role):
        return self.registry.authenticate(self.tokens[role], workspace=self.workspace)

    def report(self):
        return {
            "authority": copy.deepcopy(self.authority_backend.documents),
            "candidates": copy.deepcopy(self.candidate_backend.documents),
            "audit": self.audit.read(),
            "credentials": copy.deepcopy(self.credential_backend.documents),
        }


class ProtectedProposalContractTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")))
        self.env = ProposalEnvironment()
        self.client = self.enterContext(TestClient(
            self.env.app, base_url="http://127.0.0.1:15311", client=("127.0.0.1", 12345)))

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
        token = self.tokens_for(token)
        result = self.rpc(name, arguments, token)
        self.assertFalse(result.get("isError"), result)
        return result["structuredContent"]

    def refused(self, name, arguments, token="proposer", code=None):
        token = self.tokens_for(token)
        result = self.rpc(name, arguments, token)
        self.assertTrue(result.get("isError"), result)
        text = result["content"][0]["text"]
        if code is not None:
            self.assertTrue(text == code or text.endswith(": " + code), (text, code, result))
        return text

    def submit(self, operation, intent, request_id, *, token="proposer", **fields):
        arguments = {"operation": operation, "intent": intent,
                     "request_id": request_id, **fields}
        return self.ok("memory_proposal_submit", arguments, self.env.tokens[token])

    def preview(self, proposal_id, decision="approve", token="reviewer"):
        return self.ok("memory_proposal_preview",
                       {"proposal_id": proposal_id, "decision": decision}, self.env.tokens[token])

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

    # -- explicit add/edit/forget proposal lifecycle -----------------------

    def test_explicit_add_edit_forget_proposals_apply_once_and_bind_revision_and_intent(self):
        before = self.env.report()
        add = self.submit("add", "Remember the synthetic protected lantern codename.",
                          "hermes-add-1", content="The synthetic protected codename is Copper Lantern.",
                          source="hermes-builtin:memory", category="general")
        self.assertEqual(add["operation"], "add")
        self.assertEqual(add["status"], "pending")
        self.assertIsNone(add["target"])
        self.assertEqual(add["expected_revision"], 0)
        self.assertEqual(add["owner_actor"], self.env.records["proposer"]["principal_id"])
        self.assertEqual(add["content_sha256"], _digest("The synthetic protected codename is Copper Lantern."))
        self.assertRegex(add["proposal_id"], r"^proposal-[0-9a-f]{64}$")
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(before["authority"], {})
        inspected = self.ok("memory_proposal_inspect", {"proposal_id": add["proposal_id"]},
                            self.env.tokens["proposer"])
        self.assertEqual(inspected["content"], "The synthetic protected codename is Copper Lantern.")
        self.assertEqual(inspected["intent"], "Remember the synthetic protected lantern codename.")
        listed = self.ok("memory_proposal_list", {"state": "pending"}, self.env.tokens["proposer"])
        self.assertEqual([row["proposal_id"] for row in listed["proposals"]], [add["proposal_id"]])

        preview = self.preview(add["proposal_id"])
        for field in ("version", "operation", "decision", "namespace", "workspace", "scope",
                      "proposal_id", "proposal_revision", "proposal_sha256", "target",
                      "expected_revision", "authority_content_sha256", "content_sha256",
                      "intent_sha256", "owner_actor", "reviewer_principal_id", "expires_at",
                      "review_envelope_sha256"):
            self.assertIn(field, preview)
        self.assertEqual(preview["operation"], "add")
        self.assertEqual(preview["decision"], "approve")
        self.assertEqual(preview["target"],
                         self.env.authority.request_ident("proposal-apply:" + add["proposal_id"]))
        self.assertEqual(preview["proposal_revision"], 1)
        self.assertEqual(preview["intent_sha256"], _digest("Remember the synthetic protected lantern codename."))
        self.assertEqual(preview["owner_actor"], self.env.records["proposer"]["principal_id"])
        self.assertEqual(preview["reviewer_principal_id"], self.env.records["reviewer"]["principal_id"])
        self.assertEqual(self.env.authority_backend.documents, {})

        args = self.decision_args(add, preview, "approve-add-once")
        approved = self.ok("memory_proposal_decide", args, self.env.tokens["reviewer"])
        self.assertEqual((approved["status"], approved["decision"], approved["replayed"]),
                         ("approved", "approved", False))
        self.assertEqual(approved["target"], preview["target"])
        self.assertEqual(approved["revision"], 1)
        self.assertEqual(approved["operation_receipt"]["decision_gate_epoch"], 1)
        row = self.env.authority.inspect(preview["target"])
        self.assertEqual((row["content"], row["revision"]),
                         ("The synthetic protected codename is Copper Lantern.", 1))
        final_proposal = self.env.aggregate.get(add["proposal_id"])
        self.assertEqual((final_proposal["status"], final_proposal["revision"]), ("reviewed", 2))
        self.assertEqual(final_proposal["payload"]["review_actor"],
                         self.env.records["reviewer"]["principal_id"])
        decision_events = [event for event in self.env.audit.read()
                           if event["operation"] == "proposal_decide"]
        self.assertEqual(len(decision_events), 1)
        self.assertEqual(decision_events[0]["principal"],
                         self.env.records["reviewer"]["principal_id"])
        self.assertEqual(decision_events[0]["outcome"], "confirmed")
        committed = self.env.report()

        replay = self.ok("memory_proposal_decide", args, self.env.tokens["reviewer"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["operation_receipt"], approved["operation_receipt"])
        self.assertEqual(self.env.report(), committed)
        self.refused("memory_proposal_decide",
                     self.decision_args(add, preview, "approve-add-fresh"),
                     self.env.tokens["reviewer"], "conflict")
        self.assertEqual(self.env.report(), committed)

        # Edit proposal binds the exact target and current revision.
        changed = "The synthetic protected codename is Cobalt Lantern."
        edit = self.submit("edit", "Correct the protected codename from Copper to Cobalt.",
                           "hermes-edit-1", target=preview["target"], expected_revision=1,
                           content=changed, source="hermes-builtin:memory")
        self.assertEqual((edit["operation"], edit["target"], edit["expected_revision"]),
                         ("edit", preview["target"], 1))
        edit_preview = self.preview(edit["proposal_id"])
        self.assertEqual(edit_preview["authority_content_sha256"],
                         _digest("The synthetic protected codename is Copper Lantern."))
        # Wrong intent confirmation is refused before mutation.
        self.refused("memory_proposal_decide",
                     self.decision_args(edit, edit_preview, "edit-wrong-intent",
                                        confirmed_intent_sha256="0" * 64),
                     self.env.tokens["reviewer"], "conflict")
        edited = self.ok("memory_proposal_decide",
                         self.decision_args(edit, edit_preview, "approve-edit-once"),
                         self.env.tokens["reviewer"])
        self.assertEqual(edited["revision"], 2)
        row = self.env.authority.inspect(preview["target"])
        self.assertEqual((row["content"], row["revision"]), (changed, 2))

        forget = self.submit("forget", "Remove the obsolete protected codename entry.",
                             "hermes-forget-1", target=preview["target"], expected_revision=2)
        self.assertEqual((forget["operation"], forget["expected_revision"]), ("forget", 2))
        forget_preview = self.preview(forget["proposal_id"])
        forget_args = self.decision_args(forget, forget_preview, "approve-forget-once")
        forgotten = self.ok("memory_proposal_decide", forget_args, self.env.tokens["reviewer"])
        self.assertEqual((forgotten["status"], forgotten["revision"]), ("approved", 3))
        self.assertEqual(forgotten["operation_receipt"]["resulting_revision"], 3)
        tombstone = self.env.authority_backend.documents[preview["target"]]["_source"]
        self.assertEqual((tombstone["state"], tombstone["revision"]), ("forgotten", 3))
        # The forget receipt is bound to the authenticated reviewer actor.
        self.assertEqual(tombstone["retention_receipt"]["actor"],
                         self.env.records["reviewer"]["principal_id"])

    def test_stale_revision_missing_target_and_tampered_intent_are_refused(self):
        add = self.submit("add", "Seed one exact proposal.",
                          "stale-add", content="Synthetic seed fact.",
                          source="hermes-builtin:memory", category="general")
        preview = self.preview(add["proposal_id"])
        self.assertEqual(preview["expected_revision"], 0)
        approved = self.ok("memory_proposal_decide",
                           self.decision_args(add, preview, "stale-seed"), self.env.tokens["reviewer"])
        target = approved["target"]
        edit = self.submit("edit", "Edit the seed fact at revision 1.", "stale-edit-1",
                           target=target, expected_revision=1, content="Synthetic edited fact.",
                           source="hermes-builtin:memory")
        edit_preview = self.preview(edit["proposal_id"])
        # A stale read inside the envelope cannot be reused after the authority moved.
        self.env.authority.correct(target, "Other writer changed it.", "hermes-builtin:memory", 1,
                                   actor="other")
        before = self.env.report()
        self.refused("memory_proposal_decide",
                     self.decision_args(edit, edit_preview, "stale-edit-decide"),
                     self.env.tokens["reviewer"], "conflict")
        self.assertEqual(self.env.report(), before)
        # A proposal whose target does not exist cannot be previewed.
        missing = self.submit("forget", "Forget a missing synthetic target.", "missing-forget",
                              target="a" * 64, expected_revision=1)
        self.refused("memory_proposal_preview",
                     {"proposal_id": missing["proposal_id"], "decision": "approve"},
                     self.env.tokens["reviewer"], "conflict")
        # Tampered proposal payload (intent changed without digest update) fails closed.
        self.env.aggregate.update(edit["proposal_id"], expected_revision=1,
                                  changes={"intent": "Tampered intent."},
                                  request_id="tamper-intent")
        self.refused("memory_proposal_inspect",
                     {"proposal_id": edit["proposal_id"]},
                     self.env.tokens["reviewer"], "conflict")

    def test_direct_and_alternate_mutations_refused_and_capability_matrix(self):
        add = self.submit("add", "Proposal for matrix checks.", "matrix-add",
                          content="Synthetic matrix fact.", source="hermes-builtin:memory",
                          category="general")
        target = self.env.authority.request_ident("proposal-apply:" + add["proposal_id"])
        preview = self.preview(add["proposal_id"])
        before = self.env.report()
        direct = [
            ("memory_remember", {"content": "direct", "source": "probe"}),
            ("memory_correct", {"id": "missing", "content": "direct", "source": "probe",
                                "expected_revision": 1}),
            ("memory_forget", {"id": "missing", "expected_revision": 1}),
            ("memory_set_retention", {"id": "missing", "expires_at": "2030-01-01T00:00:00Z",
                                      "expected_revision": 1}),
        ]
        for role in ("proposer", "reviewer", "receipt", "reader", "writer", "admin"):
            for name, arguments in direct:
                with self.subTest(role=role, tool=name):
                    self.assertTrue(self.rpc(name, arguments, self.env.tokens[role]).get("isError"))
        # Wrong capability for every proposal tool.
        decide_args = self.decision_args(add, preview, "matrix-decide")
        matrix = [
            ("proposer", "memory_proposal_preview", {"proposal_id": add["proposal_id"]}),
            ("proposer", "memory_proposal_decide", decide_args),
            ("proposer", "memory_proposal_receipt",
             {"proposal_id": add["proposal_id"], "request_id": "matrix-decide"}),
            ("reviewer", "memory_proposal_submit",
             {"operation": "add", "intent": "reviewer submit", "request_id": "reviewer-submit",
              "content": "x", "source": "hermes-builtin:memory", "category": "general"}),
            ("receipt", "memory_proposal_submit",
             {"operation": "add", "intent": "receipt submit", "request_id": "receipt-submit",
              "content": "x", "source": "hermes-builtin:memory", "category": "general"}),
            ("receipt", "memory_proposal_preview", {"proposal_id": add["proposal_id"]}),
            ("receipt", "memory_proposal_decide", decide_args),
            ("reader", "memory_proposal_submit",
             {"operation": "add", "intent": "reader submit", "request_id": "reader-submit",
              "content": "x", "source": "hermes-builtin:memory", "category": "general"}),
            ("reader", "memory_proposal_inspect", {"proposal_id": add["proposal_id"]}),
            ("reader", "memory_proposal_list", {}),
            ("reader", "memory_proposal_receipt",
             {"proposal_id": add["proposal_id"], "request_id": "matrix-decide"}),
            ("writer", "memory_proposal_submit",
             {"operation": "add", "intent": "writer submit", "request_id": "writer-submit",
              "content": "x", "source": "hermes-builtin:memory", "category": "general"}),
            ("writer", "memory_proposal_receipt",
             {"proposal_id": add["proposal_id"], "request_id": "matrix-decide"}),
        ]
        for role, name, arguments in matrix:
            with self.subTest(role=role, tool=name):
                self.refused(name, arguments, self.env.tokens[role], "request_denied")
        # Foreign proposer sees not_found for another owner's proposal.
        self.refused("memory_proposal_inspect", {"proposal_id": add["proposal_id"]},
                     self.env.tokens["proposer_two"], "not_found")
        self.assertEqual(self.ok("memory_proposal_list", {}, self.env.tokens["proposer_two"])["proposals"], [])
        self.assertEqual(self.env.report(), before)

    def test_actor_and_scope_come_from_authentication_not_payload(self):
        add = self.submit("add", "Actor binding synthetic proposal.", "actor-add",
                          content="Actor binding synthetic fact.", source="hermes-builtin:memory",
                          category="general")
        preview = self.preview(add["proposal_id"])
        decide_args = self.decision_args(add, preview, "actor-decide")
        # Caller-supplied identity/scope fields are rejected by the strict MCP schema.
        for extra in ({"actor": self.env.records["reviewer"]["principal_id"]},
                      {"reviewer_principal_id": self.env.records["reviewer"]["principal_id"]},
                      {"scope": {"namespace": "synthetic", "workspace": "other"}}):
            with self.subTest(extra=extra):
                result = self.rpc("memory_proposal_decide", {**decide_args, **extra},
                                  self.env.tokens["proposer"])
                self.assertTrue(result.get("isError"))
        self.assertFalse(self.rpc("memory_proposal_submit", {
            "operation": "add", "intent": "spoof", "request_id": "spoof",
            "content": "x", "source": "probe", "category": "general",
            "owner_actor": self.env.records["reviewer"]["principal_id"],
        }, self.env.tokens["proposer"]).get("structuredContent"))
        self.assertEqual(self.env.authority_backend.documents, {})
        # A preview bound to reviewer is refused for reviewer_two.
        self.refused("memory_proposal_decide", decide_args, self.env.tokens["reviewer_two"],
                     "conflict")
        # Self approval is refused: an owner identity equal to the reviewer's is
        # rejected before any preview envelope is persisted.
        own = self.submit("add", "Self approval attempt.", "self-add",
                          content="Self approval fact.", source="hermes-builtin:memory",
                          category="general")
        self.env.aggregate.update(
            own["proposal_id"], expected_revision=1,
            changes={"owner_actor": self.env.records["reviewer"]["principal_id"]},
            request_id="force-owner")
        before = self.env.report()
        self.refused("memory_proposal_preview", {"proposal_id": own["proposal_id"]},
                     self.env.tokens["reviewer"], "request_denied")
        self.assertEqual(self.env.report(), before)

    def test_revoked_or_expired_reviewer_cannot_decide_and_revocation_wins_at_claim(self):
        add = self.submit("add", "Revocation race synthetic proposal.", "race-add",
                          content="Revocation race synthetic fact.", source="hermes-builtin:memory",
                          category="general")
        preview = self.preview(add["proposal_id"])
        args = self.decision_args(add, preview, "race-decide")
        # Revoking the reviewer capability before the decision denies with no writes.
        self.env.registry.revoke_capability(
            self.env.records["reviewer"]["principal_id"], "proposal_review")
        before = self.env.report()
        self.refused("memory_proposal_decide", args, self.env.tokens["reviewer"], "request_denied")
        self.assertEqual(self.env.report(), before)
        # A grant that expires before the decision is denied even though the cached
        # Principal still carries the capability.
        expiry = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
        expiring = self.env.registry.provision_protected(
            "expiring-reviewer", "synthetic", self.env.workspace, "proposal_review",
            expires_at=expiry)
        expiring_preview = self.ok("memory_proposal_preview",
                                   {"proposal_id": add["proposal_id"], "decision": "approve"},
                                   expiring["token"])
        expiring_principal = self.env.registry.authenticate(expiring["token"],
                                                            workspace=self.env.workspace)
        expired_now = datetime.fromisoformat(expiry.replace("Z", "+00:00")) + timedelta(seconds=1)
        before = self.env.report()
        with patch("palimpsest.opensearch_credentials._utcnow", return_value=expired_now):
            self.refused("memory_proposal_decide",
                         self.decision_args(add, expiring_preview, "expired-grant-decide"),
                         expiring["token"], "request_denied")
        self.assertEqual(self.env.report(), before)
        self.assertEqual(self.env.authority_backend.documents, {})

        # Deterministic claim-boundary race: revocation commits before the claim,
        # so the decision refuses without mutating.  This replaces the old
        # read-then-mutate window.
        fresh_reviewer = self.env.registry.provision_protected(
            "claim-race-reviewer", "synthetic", self.env.workspace, "proposal_review")
        claim_preview = self.ok("memory_proposal_preview",
                                {"proposal_id": add["proposal_id"], "decision": "approve"},
                                fresh_reviewer["token"])
        claim_principal = self.env.registry.authenticate(fresh_reviewer["token"],
                                                         workspace=self.env.workspace)
        original_claim = self.env.registry.claim_protected_review_decision

        def revoke_before_claim(principal, capability, *, decision_id, now=None):
            self.env.registry.revoke_capability(fresh_reviewer["principal_id"],
                                                "proposal_review")
            return original_claim(principal, capability, decision_id=decision_id, now=now)

        before = self.env.report()
        with patch.object(self.env.registry, "claim_protected_review_decision",
                          side_effect=revoke_before_claim):
            self.refused("memory_proposal_decide",
                         self.decision_args(add, claim_preview, "claim-race-decide"),
                         fresh_reviewer["token"], "request_denied")
        self.assertEqual(self.env.report()["authority"], before["authority"])
        self.assertEqual(self.env.report()["candidates"], before["candidates"])
        self.assertEqual(self.env.report()["audit"], before["audit"])

        # Opposite order: claim commits first, then revocation; the decision is
        # ordered before revocation and completes with a durable gate epoch.
        other_reviewer = self.env.registry.provision_protected(
            "claim-first-reviewer", "synthetic", self.env.workspace, "proposal_review")
        other_preview = self.ok("memory_proposal_preview",
                                {"proposal_id": add["proposal_id"], "decision": "approve"},
                                other_reviewer["token"])
        def revoke_after_claim(principal, capability, *, decision_id, now=None):
            claim = original_claim(principal, capability, decision_id=decision_id, now=now)
            self.env.registry.revoke_capability(other_reviewer["principal_id"],
                                                "proposal_review")
            return claim
        with patch.object(self.env.registry, "claim_protected_review_decision",
                          side_effect=revoke_after_claim):
            approved = self.ok("memory_proposal_decide",
                               self.decision_args(add, other_preview, "claim-first-decide"),
                               other_reviewer["token"])
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["operation_receipt"]["decision_gate_epoch"], 1)
        self.assertEqual(self.env.authority.inspect(approved["target"])["content"],
                         "Revocation race synthetic fact.")
        cred_doc = self.env.registry._find_principal(other_reviewer["principal_id"])["_source"]
        self.assertEqual(cred_doc["protected_review_gate"]["epoch"], 1)
        self.assertIsNotNone(cred_doc["protected_grants"][0]["revoked_at"])

    def test_preview_expiry_blocks_new_decisions_but_committed_receipt_survives_read_only(self):
        add = self.submit("add", "Expiry boundary synthetic proposal.", "expiry-add",
                          content="Expiry boundary synthetic fact.", source="hermes-builtin:memory",
                          category="general")
        preview = self.preview(add["proposal_id"])
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        args = self.decision_args(add, preview, "expiry-uncommitted")
        before = self.env.report()
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(seconds=1)):
            self.refused("memory_proposal_decide", args, self.env.tokens["reviewer"], "conflict")
            self.refused("memory_proposal_receipt", {
                "proposal_id": add["proposal_id"], "request_id": "expiry-uncommitted",
            }, self.env.tokens["receipt"], "not_found")
        self.assertEqual(self.env.report(), before)
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual([event for event in self.env.audit.read()
                          if event["operation"] == "proposal_decide"], [])

        # Commit a decision before expiry, then verify the read-only receipt lookup
        # survives preview expiry without reapplying or revealing content.
        preview2 = self.preview(add["proposal_id"])
        enough_before = expires - timedelta(seconds=10)
        with patch("palimpsest.opensearch_proposal_review._utcnow", return_value=enough_before):
            approved = self.ok("memory_proposal_decide",
                               self.decision_args(add, preview2, "expiry-committed"),
                               self.env.tokens["reviewer"])
        self.assertEqual(approved["status"], "approved")
        committed = self.env.report()
        with patch("palimpsest.opensearch_proposal_review._utcnow",
                   return_value=expires + timedelta(days=1)):
            # Expiry blocks new decisions and decision retries.
            self.refused("memory_proposal_decide",
                         self.decision_args(add, preview2, "expiry-committed"),
                         self.env.tokens["reviewer"], "conflict")
            lookup = self.ok("memory_proposal_receipt", {
                "proposal_id": add["proposal_id"], "request_id": "expiry-committed",
            }, self.env.tokens["receipt"])
        self.assertTrue(lookup["committed"])
        self.assertTrue(lookup["read_only"])
        self.assertEqual(lookup["receipt"]["decision"], "approved")
        self.assertEqual(lookup["receipt"]["resulting_revision"], 1)
        self.assertEqual(lookup["receipt"]["decision_actor"],
                         self.env.records["reviewer"]["principal_id"])
        serialized = json.dumps(lookup)
        for private in ("Expiry boundary synthetic fact.",
                        "Expiry boundary synthetic proposal."):
            self.assertNotIn(private, serialized)
        self.assertEqual(self.env.report(), committed)
        # Proposer/reviewer credentials cannot use the receipt lookup capability.
        self.refused("memory_proposal_receipt", {
            "proposal_id": add["proposal_id"], "request_id": "expiry-committed",
        }, self.env.tokens["reviewer"], "request_denied")
        self.refused("memory_proposal_receipt", {
            "proposal_id": add["proposal_id"], "request_id": "expiry-committed",
        }, self.env.tokens["proposer"], "request_denied")
        # Unknown/mismatched committed receipt request ids reveal nothing.
        self.refused("memory_proposal_receipt", {
            "proposal_id": add["proposal_id"], "request_id": "wrong-request",
        }, self.env.tokens["receipt"], "not_found")

    def test_reject_is_envelope_bound_attributed_and_replay_safe(self):
        add = self.submit("add", "Rejection contract proposal.", "reject-add",
                          content="Rejection contract fact.", source="hermes-builtin:memory",
                          category="general")
        approve_preview = self.preview(add["proposal_id"], "approve")
        self.refused("memory_proposal_decide",
                     self.decision_args(add, approve_preview, "reject-wrong-op", decision="reject"),
                     self.env.tokens["reviewer"], "conflict")
        reject_preview = self.preview(add["proposal_id"], "reject")
        args = self.decision_args(add, reject_preview, "reject-once", decision="reject")
        rejected = self.ok("memory_proposal_decide", args, self.env.tokens["reviewer"])
        self.assertEqual((rejected["status"], rejected["decision"], rejected["replayed"]),
                         ("rejected", "rejected", False))
        self.assertIsNone(rejected["revision"])
        self.assertEqual(rejected["operation_receipt"]["decision_actor"],
                         self.env.records["reviewer"]["principal_id"])
        self.assertEqual(self.env.authority_backend.documents, {})
        row = self.env.aggregate.get(add["proposal_id"])
        self.assertEqual((row["status"], row["revision"]), ("reviewed", 2))
        self.assertEqual(row["payload"]["rejection_reason"],
                         "Not approved for this protected scope.")
        committed = self.env.report()
        replay = self.ok("memory_proposal_decide", args, self.env.tokens["reviewer"])
        self.assertTrue(replay["replayed"])
        self.assertEqual(self.env.report(), committed)
        self.refused("memory_proposal_decide", {**args, "reason": "Different reason."},
                     self.env.tokens["reviewer"], "conflict")
        self.assertEqual(self.env.report(), committed)
        # Receipt lookup works for a rejected decision too, content-free.
        lookup = self.ok("memory_proposal_receipt", {
            "proposal_id": add["proposal_id"], "request_id": "reject-once",
        }, self.env.tokens["receipt"])
        self.assertEqual(lookup["receipt"]["decision"], "rejected")
        self.assertNotIn("Rejection contract fact.", json.dumps(lookup))

    def test_concurrent_proposal_decisions_have_one_winner_and_cross_process_claim_serializes_revocation(self):
        # In-process two-reviewer race still has one winner and one mutation.
        add = self.submit("add", "Concurrent proposal synthetic fact.", "concurrent-add",
                          content="Concurrent proposal synthetic fact.", source="hermes-builtin:memory",
                          category="general")
        first = self.preview(add["proposal_id"], token="reviewer")
        second = self.preview(add["proposal_id"], token="reviewer_two")
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        barrier = Barrier(2, timeout=10)
        records = [("reviewer", first, "concurrent-a"), ("reviewer_two", second, "concurrent-b")]

        def attempt(item):
            role, preview, request_id = item
            token = self.env.tokens[role]
            principal = self.env.registry.authenticate(token, workspace=self.env.workspace)
            barrier.wait()
            try:
                return proposals.decide(
                    self.env.aggregate, self.env.authority, add["proposal_id"], "approve",
                    preview["review_envelope_sha256"], preview["proposal_revision"], request_id,
                    preview["intent_sha256"], preview["content_sha256"], None, principal,
                    self.env.registry.require_live_protected_capability,
                    lambda p, d: self.env.registry.claim_protected_review_decision(
                        p, "proposal_review", decision_id=d))
            except proposals.ProtectedReviewRefusal as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, records))
        winners = [o for o in outcomes if isinstance(o, dict)]
        self.assertEqual(len(winners), 1, outcomes)
        self.assertEqual(len(self.env.authority_backend.documents), 1)
        self.assertEqual(len(self.env.aggregate.get(add["proposal_id"])["audit"]), 1)

    def test_candidate_decision_claim_and_post_expiry_receipt_are_read_only(self):
        captured = self.ok("candidate_capture", {
            "turn_id": "candidate-receipt-turn", "content": "synthetic source",
            "facts": ["Candidate receipt synthetic fact."],
            "request_id": "candidate-receipt-capture",
        }, self.env.tokens["proposer"])["candidates"][0]
        preview = self.ok("candidate_review_preview", {
            "candidate_id": captured["id"], "operation": "candidate_review_approve",
        }, self.env.tokens["reviewer"])
        args = {
            "candidate_id": captured["id"],
            "confirmed_content_sha256": captured["confirmation_sha256"],
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_revision": preview["revision"],
            "request_id": "candidate-receipt-approve",
        }
        approved = self.ok("candidate_review_approve", args, self.env.tokens["reviewer"])
        self.assertEqual((approved["status"], approved["decision_gate_epoch"]), ("approved", 1))
        cred = self.env.registry._find_principal(
            self.env.records["reviewer"]["principal_id"])["_source"]
        self.assertEqual(cred["protected_review_gate"]["epoch"], 1)
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=expires + timedelta(days=1)):
            # An already committed exact decision may finish/recover its sealed
            # promotion after expiry without minting a new decision; read-only
            # receipt lookup remains non-mutating and distinguishes effect state.
            recovered = self.ok("candidate_review_approve", args, self.env.tokens["reviewer"])
            self.assertTrue(recovered["replayed"])
            committed = self.env.report()
            lookup = self.ok("candidate_decision_receipt", {
                "candidate_id": captured["id"], "request_id": "candidate-receipt-approve",
            }, self.env.tokens["receipt"])
        self.assertTrue(lookup["committed"] and lookup["read_only"])
        self.assertTrue(lookup["decision_committed"])
        self.assertEqual(lookup["receipt"]["decision"], "approved")
        self.assertEqual(lookup["receipt"]["decision_actor"],
                         self.env.records["reviewer"]["principal_id"])
        self.assertEqual(lookup["receipt"]["memory_id"],
                         self.env.authority.request_ident("candidate-promotion:" + captured["id"]))
        self.assertEqual(lookup["receipt"]["expected_memory_id"],
                         self.env.authority.request_ident("candidate-promotion:" + captured["id"]))
        self.assertTrue(lookup["authority_effect"]["confirmed"])
        self.assertEqual(lookup["authority_effect"]["state"], "active_revision_1")
        self.assertNotIn("Candidate receipt synthetic fact.", json.dumps(lookup))
        self.assertEqual(self.env.report(), committed)
        self.refused("candidate_decision_receipt", {
            "candidate_id": captured["id"], "request_id": "wrong-request",
        }, self.env.tokens["receipt"], "not_found")
        self.refused("candidate_decision_receipt", {
            "candidate_id": captured["id"], "request_id": "candidate-receipt-approve",
        }, self.env.tokens["reviewer"], "request_denied")

        # Claimed decision serializes with revocation on the candidate path too.
        second = self.ok("candidate_capture", {
            "turn_id": "candidate-race-turn", "content": "synthetic source",
            "facts": ["Candidate claim race synthetic fact."],
            "request_id": "candidate-race-capture",
        }, self.env.tokens["proposer"])["candidates"][0]
        racer = self.env.registry.provision_protected(
            "candidate-claim-reviewer", "synthetic", self.env.workspace, "proposal_review")
        race_preview = self.ok("candidate_review_preview", {
            "candidate_id": second["id"], "operation": "candidate_review_approve",
        }, racer["token"])
        original_claim = self.env.registry.claim_protected_review_decision

        def revoke_before_claim(principal, capability, *, decision_id, now=None):
            self.env.registry.revoke_capability(racer["principal_id"], "proposal_review")
            return original_claim(principal, capability, decision_id=decision_id, now=now)

        before = self.env.report()
        with patch.object(self.env.registry, "claim_protected_review_decision",
                          side_effect=revoke_before_claim):
            self.refused("candidate_review_approve", {
                "candidate_id": second["id"],
                "confirmed_content_sha256": second["confirmation_sha256"],
                "review_envelope_sha256": race_preview["review_envelope_sha256"],
                "expected_revision": race_preview["revision"],
                "request_id": "candidate-race-approve",
            }, racer["token"], "request_denied")
        after = self.env.report()
        self.assertEqual(after["authority"], before["authority"])
        self.assertEqual(after["candidates"], before["candidates"])
        self.assertEqual(after["audit"], before["audit"])
        racer_doc = self.env.registry._find_principal(racer["principal_id"])["_source"]
        self.assertEqual(racer_doc["protected_review_gate"]["epoch"], 0)
        self.assertIsNotNone(racer_doc["protected_grants"][0]["revoked_at"])
        row = self.env.aggregate.get(second["id"])
        self.assertEqual((row["status"], row["revision"]), ("pending", 1))


class _FixtureServer:
    """Loopback synthetic fixture server shared by isolated worker processes."""

    def __init__(self, env):
        self.fixtures = {
            "protected-authority": env.authority_backend,
            "protected-candidates": env.candidate_backend,
            "protected-credentials": env.credential_backend,
            "protected-audit": env.audit_backend,
        }
        self.lock = threading.Lock()
        self.writes = []
        self.authority_mutations = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                request = json.loads(self.rfile.read(length))
                if self.path != "/rpc":
                    self.send_error(404)
                    return
                fixture = outer.fixtures[request["index"]]
                method = request["method"]
                path = request["path"]
                body = request.get("body")
                kwargs = request.get("kwargs") or {}
                for key, value in list(kwargs.items()):
                    if isinstance(value, dict) and set(value) == {"__datetime__"}:
                        kwargs[key] = datetime.fromisoformat(value["__datetime__"])
                with outer.lock:
                    try:
                        result = fixture._request(method, path, body, **kwargs)
                    except WriteConflict:
                        payload = {"__conflict__": True}
                    except Exception as exc:  # pragma: no cover - observable in test log
                        payload = {"__error__": f"{type(exc).__name__}: {exc}"}
                    else:
                        payload = {"result": result}
                        route = path.partition("?")[0]
                        if (request["index"] == "protected-authority"
                                and ("_bulk" in route
                                     or (method in ("PUT", "POST", "DELETE")
                                         and route not in ("/_search", "/_mget")))):
                            outer.authority_mutations.append({
                                "method": method, "path": route,
                            })
                        if method in ("PUT", "POST") and route.startswith(("/_doc/", "/_create/")):
                            gate = body.get("protected_review_gate") if isinstance(body, dict) else None
                            grants = body.get("protected_grants") if isinstance(body, dict) else None
                            credentials = body.get("credentials") if isinstance(body, dict) else None
                            outer.writes.append({
                                "index": request["index"], "method": method, "route": route,
                                "seq_no": result.get("_seq_no") if isinstance(result, dict) else None,
                                "gate_epoch": gate.get("epoch") if isinstance(gate, dict) else None,
                                "gate_decision": gate.get("decision_id") if isinstance(gate, dict) else None,
                                "grant_revoked": any(isinstance(g, dict) and g.get("revoked_at")
                                                     for g in (grants or [])),
                                "credential_revoked": any(isinstance(c, dict) and c.get("revoked_at")
                                                          for c in (credentials or [])),
                            })
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class ProtectedProposalCrossProcessTests(unittest.TestCase):
    def setUp(self):
        self.env = ProposalEnvironment()
        self.server = _FixtureServer(self.env)
        self.addCleanup(self.server.close)
        self.worker = Path(__file__).with_name("protected_proposal_race_worker.py")
        self.proposer = self.env.principal("proposer")
        self.admin_token = self.env.tokens["admin"]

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

    def wait_killed_worker(self, proc):
        stdout, stderr = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, -signal.SIGKILL, (stdout, stderr))

    def propose_for_cross_process(self, request_id, content):
        reviewer = self.env.registry.provision_protected(
            f"cross-recovery-reviewer-{request_id}", "synthetic", self.env.workspace,
            "proposal_review")
        reviewer_principal = self.env.registry.authenticate(
            reviewer["token"], workspace=self.env.workspace)
        proposal = proposals.submit(
            self.env.aggregate, operation="add",
            intent=f"Cross-process recovery intent {request_id}.",
            request_id=request_id, owner_actor=self.proposer.principal_id,
            content=content, source="hermes-builtin:memory", category="general")
        preview = proposals.preview(
            self.env.aggregate, self.env.authority, proposal["proposal_id"], "approve",
            reviewer_principal, self.env.registry.require_live_protected_capability)
        return reviewer, proposal, preview

    def recovery_worker_config(self, reviewer, proposal, preview, request_id, **extra):
        return {
            "server_url": self.server.url, "namespace": self.env.namespace,
            "workspace": self.env.workspace, "evidence_key_hex": self.env.evidence_key.hex(),
            "mode": "decide", "token": reviewer["token"],
            "proposal_id": proposal["proposal_id"],
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_proposal_revision": preview["proposal_revision"],
            "request_id": request_id, "confirmed_intent_sha256": preview["intent_sha256"],
            "confirmed_content_sha256": preview["content_sha256"], **extra,
        }

    def expired_recovery_config(self, reviewer, proposal, preview, request_id):
        expiry = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        return self.recovery_worker_config(
            reviewer, proposal, preview, request_id,
            now=(expiry + timedelta(seconds=1)).isoformat())

    def test_cross_process_never_dispatched_recovery_after_expiry_exactly_once(self):
        content = "Cross-process never-dispatched proposal recovery fact."
        reviewer, proposal, preview = self.propose_for_cross_process(
            "cross-never-dispatched-submit", content)
        killed = self.spawn_worker(self.recovery_worker_config(
            reviewer, proposal, preview, "cross-never-dispatched-decide",
            kill_at="before_dispatch"))
        self.wait_killed_worker(killed)
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(
            self.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
            ["payload"]["state"], "reserved")
        self.assertEqual(self.env.aggregate.get(proposal["proposal_id"])["status"], "pending")
        mutations_before = len(self.server.authority_mutations)

        recovery = self.expired_recovery_config(
            reviewer, proposal, preview, "cross-never-dispatched-decide")
        procs = [self.spawn_worker(recovery), self.spawn_worker(recovery)]
        outcomes = [self.finish_worker(proc) for proc in procs]
        for outcome in outcomes:
            if outcome["outcome"] == "refused":
                self.assertEqual(outcome["code"], "conflict", outcome)
            else:
                self.assertEqual(outcome["outcome"], "approved", outcome)
                self.assertEqual(outcome["target"], preview["target"], outcome)
                self.assertEqual(outcome["epoch"], 1, outcome)
        self.assertIn("approved", [outcome["outcome"] for outcome in outcomes], outcomes)
        self.assertEqual(len(self.env.authority_backend.documents), 1)
        self.assertEqual(self.env.authority.inspect(preview["target"])["content"], content)
        self.assertEqual(self.env.aggregate.get(proposal["proposal_id"])["status"], "reviewed")
        self.assertEqual(
            self.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
            ["payload"]["state"], "applied_observed")
        self.assertEqual(len(self.server.authority_mutations), mutations_before + 1)
        self.assertFalse([event for event in self.env.audit.read()
                          if event.get("operation") == "proposal_decide"
                          and event.get("outcome") == "confirmed"])

    def test_cross_process_dispatched_missing_target_fails_closed_without_writes(self):
        reviewer, proposal, preview = self.propose_for_cross_process(
            "cross-dispatched-submit", "Cross-process dispatched missing target fact.")
        killed = self.spawn_worker(self.recovery_worker_config(
            reviewer, proposal, preview, "cross-dispatched-decide",
            kill_at="after_dispatch_before_apply"))
        self.wait_killed_worker(killed)
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(
            self.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
            ["payload"]["state"], "dispatched")
        mutations_before = len(self.server.authority_mutations)
        candidates_before = copy.deepcopy(self.env.candidate_backend.documents)

        recovery = self.expired_recovery_config(
            reviewer, proposal, preview, "cross-dispatched-decide")
        outcomes = [self.finish_worker(self.spawn_worker(recovery)) for _ in range(2)]
        self.assertEqual(outcomes, [{"outcome": "refused", "code": "conflict"}] * 2,
                         outcomes)
        self.assertEqual(len(self.server.authority_mutations), mutations_before)
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(self.env.candidate_backend.documents, candidates_before)
        self.assertEqual(
            self.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
            ["payload"]["state"], "dispatched")
        self.assertEqual(self.env.aggregate.get(proposal["proposal_id"])["status"], "pending")

    def test_cross_process_applied_then_removed_fails_closed_without_writes(self):
        reviewer, proposal, preview = self.propose_for_cross_process(
            "cross-applied-removed-submit", "Cross-process applied then removed fact.")
        killed = self.spawn_worker(self.recovery_worker_config(
            reviewer, proposal, preview, "cross-applied-removed-decide",
            kill_at="after_apply_before_provenance"))
        self.wait_killed_worker(killed)
        target = preview["target"]
        self.assertIn(target, self.env.authority_backend.documents)
        self.assertEqual(
            self.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
            ["payload"]["state"], "dispatched")
        self.env.authority_backend.documents.pop(target)
        self.assertNotIn(target, self.env.authority_backend.documents)
        mutations_before = len(self.server.authority_mutations)
        candidates_before = copy.deepcopy(self.env.candidate_backend.documents)

        recovery = self.expired_recovery_config(
            reviewer, proposal, preview, "cross-applied-removed-decide")
        outcomes = [self.finish_worker(self.spawn_worker(recovery)) for _ in range(2)]
        self.assertEqual(outcomes, [{"outcome": "refused", "code": "conflict"}] * 2,
                         outcomes)
        self.assertEqual(len(self.server.authority_mutations), mutations_before)
        self.assertNotIn(target, self.env.authority_backend.documents)
        self.assertEqual(self.env.candidate_backend.documents, candidates_before)
        self.assertEqual(
            self.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
            ["payload"]["state"], "dispatched")
        self.assertEqual(self.env.aggregate.get(proposal["proposal_id"])["status"], "pending")

    def test_cross_process_applied_target_present_reconciles_without_authority_write(self):
        reviewer, proposal, preview = self.propose_for_cross_process(
            "cross-applied-present-submit", "Cross-process applied present fact.")
        killed = self.spawn_worker(self.recovery_worker_config(
            reviewer, proposal, preview, "cross-applied-present-decide",
            kill_at="after_apply_before_provenance"))
        self.wait_killed_worker(killed)
        target = preview["target"]
        self.assertIn(target, self.env.authority_backend.documents)
        mutations_before = len(self.server.authority_mutations)
        recovery = self.expired_recovery_config(
            reviewer, proposal, preview, "cross-applied-present-decide")
        approved = self.finish_worker(self.spawn_worker(recovery))
        self.assertEqual(approved, {"outcome": "approved", "target": target, "epoch": 1})
        self.assertEqual(len(self.server.authority_mutations), mutations_before)
        self.assertEqual(len(self.env.authority_backend.documents), 1)
        self.assertEqual(
            self.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
            ["payload"]["state"], "applied_observed")
        self.assertEqual(self.env.aggregate.get("proposaleffect-" + proposal["proposal_id"])
                         ["payload"]["observed_revision"], 1)
        self.assertEqual(self.env.aggregate.get(proposal["proposal_id"])["status"], "reviewed")

    def test_cross_process_decision_claim_and_revocation_serialize(self):
        rounds = [
            # (name, decision delay, revocation delay, mode)
            ("decision-first-grant", 0.0, 0.45, "revoke"),
            ("revocation-first-grant", 0.45, 0.0, "revoke"),
            ("decision-first-credential", 0.0, 0.45, "revoke_credential"),
            ("revocation-first-credential", 0.45, 0.0, "revoke_credential"),
        ]
        outcomes = []
        for ordinal, (name, decide_delay, revoke_delay, mode) in enumerate(rounds):
            agent = f"race-reviewer-{ordinal}"
            reviewer = self.env.registry.provision_protected(
                agent, "synthetic", self.env.workspace, "proposal_review")
            reviewer_principal = self.env.registry.authenticate(
                reviewer["token"], workspace=self.env.workspace)
            content = f"Cross-process synthetic race fact {ordinal}."
            proposal = proposals.submit(
                self.env.aggregate, operation="add", intent=f"Cross-process race intent {ordinal}.",
                request_id=f"cross-process-race-{ordinal}", owner_actor=self.proposer.principal_id,
                content=content, source="hermes-builtin:memory", category="general")
            preview = proposals.preview(
                self.env.aggregate, self.env.authority, proposal["proposal_id"], "approve",
                reviewer_principal, self.env.registry.require_live_protected_capability)
            before_authority = len(self.env.authority_backend.documents)
            common = {"server_url": self.server.url, "namespace": self.env.namespace,
                      "workspace": self.env.workspace,
                      "evidence_key_hex": self.env.evidence_key.hex()}
            decide_config = {
                **common, "mode": "decide", "token": reviewer["token"],
                "proposal_id": proposal["proposal_id"],
                "review_envelope_sha256": preview["review_envelope_sha256"],
                "expected_proposal_revision": preview["proposal_revision"],
                "request_id": f"cross-decide-{ordinal}",
                "confirmed_intent_sha256": preview["intent_sha256"],
                "confirmed_content_sha256": preview["content_sha256"],
                "delay": decide_delay,
            }
            revoke_config = {
                **common, "mode": mode, "principal_id": reviewer["principal_id"],
                "credential_id": reviewer["credential_id"],
                "admin_token": self.admin_token, "delay": revoke_delay,
            }
            decide_proc = self.spawn_worker(decide_config)
            revoke_proc = self.spawn_worker(revoke_config)
            decide_outcome = self.finish_worker(decide_proc)
            revoke_outcome = self.finish_worker(revoke_proc)
            self.assertIn(revoke_outcome["outcome"], ("revoked", "credential_revoked"),
                          (name, revoke_outcome))
            doc = self.env.registry._find_principal(reviewer["principal_id"])["_source"]
            gate = doc["protected_review_gate"]
            proposal_row = self.env.aggregate.get(proposal["proposal_id"])
            doc_id = self.env.registry._principal_doc_id(agent, "synthetic")
            writes = [entry for entry in self.server.writes
                      if entry["index"] == "protected-credentials"
                      and doc_id in entry["route"]]
            claim_writes = [entry for entry in writes if entry["gate_epoch"] == 1]
            revoked_writes = [entry for entry in writes if entry["grant_revoked"] or entry["credential_revoked"]]
            if decide_outcome["outcome"] == "approved":
                # Claim linearized before the revocation write; the decision and its
                # single authority mutation completed after revocation returned.
                self.assertEqual(gate["epoch"], 1, (name, gate))
                self.assertIsNotNone(gate["decision_id"], name)
                self.assertEqual(proposal_row["status"], "reviewed", name)
                self.assertEqual(proposal_row["payload"]["decision"], "approved", name)
                self.assertEqual(len(self.env.authority_backend.documents), before_authority + 1, name)
                self.assertEqual(self.env.authority.inspect(preview["target"])["content"], content, name)
                self.assertTrue(claim_writes and revoked_writes, (name, writes))
                claim_seq = min(entry["seq_no"] for entry in claim_writes)
                revoke_seq = max(entry["seq_no"] for entry in revoked_writes)
                self.assertLess(claim_seq, revoke_seq, (name, write := writes))
            else:
                self.assertEqual(decide_outcome["outcome"], "refused", (name, decide_outcome))
                self.assertIn(decide_outcome["code"], ("request_denied", "unauthorized"), name)
                self.assertEqual(gate["epoch"], 0, (name, gate))
                self.assertIsNone(gate["decision_id"], name)
                self.assertEqual(proposal_row["status"], "pending", name)
                self.assertEqual(proposal_row["payload"].get("decision", "pending"), "pending", name)
                self.assertEqual(len(self.env.authority_backend.documents), before_authority, name)
                self.assertNotIn(preview["target"], self.env.authority_backend.documents, name)
                self.assertEqual([entry for entry in writes if entry["gate_epoch"] == 1], [], name)
            outcomes.append(decide_outcome["outcome"])
        self.assertIn("approved", outcomes, outcomes)
        self.assertIn("refused", outcomes, outcomes)

    def test_cross_process_wrong_evidence_key_refuses_and_provisioned_key_approves(self):
        reviewer = self.env.registry.provision_protected(
            "cross-process-key-reviewer", "synthetic", self.env.workspace, "proposal_review")
        reviewer_principal = self.env.registry.authenticate(
            reviewer["token"], workspace=self.env.workspace)
        content = "Cross-process synthetic evidence key fact."
        proposal = proposals.submit(
            self.env.aggregate, operation="add", intent="Cross-process key proof intent.",
            request_id="cross-process-key-submit", owner_actor=self.proposer.principal_id,
            content=content, source="hermes-builtin:memory", category="general")
        preview = proposals.preview(
            self.env.aggregate, self.env.authority, proposal["proposal_id"], "approve",
            reviewer_principal, self.env.registry.require_live_protected_capability)
        common = {"server_url": self.server.url, "namespace": self.env.namespace,
                  "workspace": self.env.workspace, "mode": "decide",
                  "token": reviewer["token"], "proposal_id": proposal["proposal_id"],
                  "review_envelope_sha256": preview["review_envelope_sha256"],
                  "expected_proposal_revision": preview["proposal_revision"],
                  "request_id": "cross-process-key-decide",
                  "confirmed_intent_sha256": preview["intent_sha256"],
                  "confirmed_content_sha256": preview["content_sha256"]}
        # Seal the claim in the parent under the provisioned key, losing only
        # the seal reply; fresh independent processes must then verify it.
        original_update = self.env.aggregate.update
        lost = {"done": False}

        def lose_seal_ack(*args, **kwargs):
            response = original_update(*args, **kwargs)
            if (not lost["done"]
                    and str(kwargs.get("request_id", "")).startswith("proposal-claim-proof:")):
                lost["done"] = True
                raise RuntimeError("seal acknowledgement lost")
            return response

        def parent_decide():
            return proposals.decide(
                self.env.aggregate, self.env.authority, proposal["proposal_id"], "approve",
                preview["review_envelope_sha256"], preview["proposal_revision"],
                "cross-process-key-decide", preview["intent_sha256"],
                preview["content_sha256"], None, reviewer_principal,
                self.env.registry.require_live_protected_capability,
                lambda principal, decision_id: self.env.registry.claim_protected_review_decision(
                    principal, "proposal_review", decision_id=decision_id))

        with patch.object(self.env.aggregate, "update", side_effect=lose_seal_ack):
            with self.assertRaises(RuntimeError):
                parent_decide()
        self.assertTrue(lost["done"])
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(self.env.aggregate.get("proposalclaim-" + proposal["proposal_id"])["revision"], 2)

        wrong = dict(common, evidence_key_hex="00" * 32)
        refused = self.finish_worker(self.spawn_worker(wrong))
        self.assertEqual(refused, {"outcome": "refused",
                                   "code": "protected_review_unavailable"})
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(self.env.aggregate.get(proposal["proposal_id"])["status"], "pending")

        correct = dict(common, evidence_key_hex=self.env.evidence_key.hex())
        approved = self.finish_worker(self.spawn_worker(correct))
        self.assertEqual(approved["outcome"], "approved")
        self.assertEqual(len(self.env.authority_backend.documents), 1)
        self.assertEqual(self.env.authority.inspect(approved["target"])["content"], content)
        self.assertEqual(self.env.aggregate.get(proposal["proposal_id"])["status"], "reviewed")


if __name__ == "__main__":
    unittest.main()
