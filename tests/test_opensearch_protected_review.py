"""Opt-in protected review on the OpenSearch authority (offline contract tests).

These tests exercise the real authority MCP app over the in-memory fixture
backends used by the rest of the OpenSearch suite.  They do not open a socket,
start a live OpenSearch node or touch production state.
"""
from __future__ import annotations

import copy
import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from adapters.opensearch_credential_integration import OpenSearchAuthorityCredentialAdapter
from contracts.operations import RequestDenied
from palimpsest.opensearch_aggregate import AggregateConflict, OpenSearchAggregate
from palimpsest.opensearch_audit import OpenSearchAuditChain
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class SearchFixture(OpenSearchFixture):
    """Dictionary fixture with the tiny search subset credentials/candidates use."""

    def __init__(self, index="protected-fixture", *, cluster="cluster-a", index_uuid="index-a"):
        super().__init__()
        self.index = index
        self.index_uuid = index_uuid
        self.cluster_uuid = cluster
        self.cluster_name = "protected-fixture"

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
        after = body.get("search_after") if isinstance(body, dict) else None
        sort = body.get("sort") if isinstance(body, dict) else None
        if isinstance(sort, list) and sort:
            first = sort[0]
            if isinstance(first, dict) and "resource_id" in first:
                hits.sort(key=lambda hit: hit["_source"].get("resource_id", ""))
                if isinstance(after, list) and after:
                    hits = [hit for hit in hits if hit["_source"].get("resource_id", "") > after[0]]
                for hit in hits:
                    hit["sort"] = [hit["_source"].get("resource_id")]
            elif isinstance(first, dict) and "_id" in first:
                hits.sort(key=lambda hit: hit["_id"])
                if isinstance(after, list) and after:
                    hits = [hit for hit in hits if hit["_id"] > after[0]]
                for hit in hits:
                    hit["sort"] = [hit["_id"]]
        if isinstance(body, dict) and "from" in body:
            start = body["from"]
            hits = hits[start:start + body.get("size", len(hits))]
        if isinstance(body, dict) and "size" in body and "from" not in body:
            hits = hits[:body["size"]]
        response = {
            "timed_out": False, "terminated_early": False,
            "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
            "hits": {"hits": hits},
        }
        if isinstance(body, dict) and body.get("track_total_hits") is True:
            response["hits"]["total"] = {"relation": "eq", "value": len(hits)}
        return response

    def _request(self, method, path, body=None, **kwargs):
        route, _, _query = path.partition("?")
        if route == "/" and kwargs.get("root"):
            return {"cluster_name": self.cluster_name, "cluster_uuid": self.cluster_uuid,
                    "version": {"distribution": "opensearch", "number": "3.10.1"}}
        if route == "/_search" and method == "POST":
            return self._search(body)
        return super()._request(method, path, body, **kwargs)


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


_SYNTHETIC_EVIDENCE_KEY = hashlib.sha256(
    b"synthetic-protected-proposal-evidence-key-fixture-only").digest()


class ProtectedEnvironment:
    def __init__(self, *, protected=True):
        self.namespace, self.workspace = "synthetic", "protected"
        self.authority_backend = SearchFixture("protected-authority", cluster="protected-cluster",
                                               index_uuid="authority-index")
        self.authority = OpenSearchAuthority(self.authority_backend, Embeddings(),
                                             self.namespace, self.workspace)
        self.authority.initialize()
        self.candidate_backend = SearchFixture("protected-candidates", cluster="protected-cluster",
                                               index_uuid="candidate-index")
        self.aggregate = OpenSearchAggregate(self.candidate_backend, self.namespace, self.workspace,
                                             evidence_key=_SYNTHETIC_EVIDENCE_KEY)
        self.aggregate.initialize()
        self.candidates = OpenSearchCandidateService(self.aggregate)
        self.credential_backend = SearchFixture("protected-credentials", cluster="protected-cluster",
                                                index_uuid="credential-index")
        self.registry = OpenSearchCredentialRegistry(self.credential_backend, self.namespace,
                                                     self.workspace, protected_review=protected)
        self.registry.initialize()
        self.audit_backend = SearchFixture("protected-audit", cluster="protected-cluster",
                                           index_uuid="audit-index")
        self.audit = OpenSearchAuditChain(self.audit_backend, self.namespace, self.workspace)
        self.audit.initialize()
        self.records = {
            "reader": self.registry.provision("reader", "synthetic", self.workspace, role="agent"),
            "writer": self.registry.provision("writer", "synthetic", self.workspace, role="read-write"),
            "admin": self.registry.provision("admin", "synthetic", self.workspace, role="admin"),
        }
        if protected:
            self.records.update({
                "proposer": self.registry.provision_protected(
                    "proposer", "synthetic", self.workspace, "proposal_submit"),
                "proposer_two": self.registry.provision_protected(
                    "proposer-two", "synthetic", self.workspace, "proposal_submit"),
                "reviewer": self.registry.provision_protected(
                    "reviewer", "synthetic", self.workspace, "proposal_review"),
                "reviewer_two": self.registry.provision_protected(
                    "reviewer-two", "synthetic", self.workspace, "proposal_review"),
            })
        self.app = create_authority_app(
            self.authority, OpenSearchAuthorityCredentialAdapter(self.registry),
            candidate_service=self.candidates, audit_chain=self.audit,
            protected_review=protected)
        self.protected = protected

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
        }


class ProtectedReviewContractTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")))
        self.env = ProtectedEnvironment()
        self.client = self.enterContext(TestClient(
            self.env.app, base_url="http://127.0.0.1:15301", client=("127.0.0.1", 12345)))
        self.requests = []

    def rpc(self, name, arguments, token="reviewer"):
        result = self.client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": name, "arguments": arguments}}).json()["result"]
        if not result.get("isError") and "structuredContent" not in result:
            result["structuredContent"] = json.loads(result["content"][0]["text"])
        return result

    def ok(self, name, arguments, token="reviewer"):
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

    def propose(self, text="Synthetic protected proposal.", *, token="proposer"):
        token = self.env.tokens[token]
        result = self.ok("candidate_capture", {
            "turn_id": "synthetic-turn-" + _digest(text)[:12],
            "content": "synthetic source", "facts": [text],
            "request_id": "capture-" + _digest(text)[:16],
        }, token)
        candidate = result["candidates"][0]
        return candidate, candidate["confirmation_sha256"]

    def preview(self, candidate_id, *, token="reviewer", operation="candidate_review_approve"):
        return self.ok("candidate_review_preview", {
            "candidate_id": candidate_id, "operation": operation,
        }, self.env.tokens[token])

    def approval(self, preview, digest, request_id="approve-once", **overrides):
        arguments = {
            "candidate_id": preview["candidate_id"],
            "confirmed_content_sha256": digest,
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_revision": preview["revision"],
            "request_id": request_id,
        }
        arguments.update(overrides)
        return arguments

    def test_startup_fails_closed_without_native_protected_credentials(self):
        with self.assertRaisesRegex(ValueError, "protected review"):
            create_authority_app(self.env.authority, AuthorityCredentials(
                "r" * 32, "w" * 32, self.env.workspace), candidate_service=self.env.candidates,
                protected_review=True)
        legacy_registry = OpenSearchCredentialRegistry(
            SearchFixture("legacy-credentials", cluster="legacy-cluster", index_uuid="legacy-index"),
            self.env.namespace, self.env.workspace)
        legacy_registry.initialize()
        with self.assertRaisesRegex(ValueError, "protected review"):
            create_authority_app(self.env.authority, OpenSearchAuthorityCredentialAdapter(legacy_registry),
                                 candidate_service=self.env.candidates, protected_review=True)
        with self.assertRaisesRegex(ValueError, "protected review is not enabled"):
            legacy_registry.provision_protected("p", "d", self.env.workspace, "proposal_submit")

    def test_direct_and_alternate_mutation_paths_are_denied_with_no_state_change(self):
        candidate, digest = self.propose("The protected proposal names Copper Lantern.")
        target = candidate["id"]
        before = self.env.report()
        self.assertEqual(before["authority"], {})
        direct_writes = [
            ("memory_remember", {"content": "direct write", "source": "probe"}),
            ("memory_correct", {"id": "missing", "content": "direct", "source": "probe",
                                "expected_revision": 1}),
            ("memory_forget", {"id": "missing", "expected_revision": 1}),
            ("memory_set_retention", {"id": "missing", "expires_at": "2030-01-01T00:00:00Z",
                                      "expected_revision": 1}),
            ("memory_retention_execute", {"now": "2030-01-01T00:00:00Z",
                                          "policy_version": "opensearch-retention-v1",
                                          "preview_hash": "0" * 64, "confirmed": True,
                                          "request_id": "retention-execute"}),
        ]
        unconfigured_mutations = [
            ("memory_bsc_put_association", {"subject": "copper", "relation": "owner",
                                            "value": "lantern"}),
            ("memory_doc_sync", {"name": "MEMORY.md", "content_b64": "eA==",
                                 "sha256": _digest("x"), "expected_revision": 0}),
        ]
        decision_args = self.approval({"candidate_id": target, "revision": 1,
                                       "review_envelope_sha256": "0" * 64}, digest,
                                      request_id="denied-decision")
        reject_args = {"candidate_id": target, "request_id": "denied-reject",
                       "review_envelope_sha256": "0" * 64, "expected_revision": 1}
        for role in ("proposer", "writer", "admin", "reviewer"):
            token = self.env.tokens[role]
            for name, arguments in direct_writes:
                with self.subTest(role=role, tool=name):
                    self.refused(name, arguments, token, "request_denied")
            for name, arguments in unconfigured_mutations:
                with self.subTest(role=role, tool=name):
                    self.assertTrue(self.rpc(name, arguments, token).get("isError"))
            if role != "reviewer":
                for name in ("candidate_approve", "candidate_review_approve", "candidate_recover"):
                    with self.subTest(role=role, tool=name):
                        self.refused(name, decision_args, token, "request_denied")
                with self.subTest(role=role, tool="candidate_reject"):
                    self.refused("candidate_reject", reject_args, token, "request_denied")
        for role in ("writer", "admin", "reviewer"):
            with self.subTest(role=role, tool="candidate_capture"):
                self.refused("candidate_capture", {
                    "turn_id": "denied", "content": "source", "facts": ["denied"],
                    "request_id": "denied-capture",
                }, self.env.tokens[role], "request_denied")
        # Reviewers cannot propose; generic writers can still perform read-only reads.
        self.refused("candidate_review_preview", {"candidate_id": target}, self.env.tokens["proposer"],
                     "request_denied")
        self.refused("candidate_review_preview", {"candidate_id": target}, self.env.tokens["writer"],
                     "request_denied")
        self.assertEqual(self.env.report(), before)

        # Proposer status is owner-scoped: another proposer sees the same answer
        # for a real foreign proposal and an absent id.
        self.assertEqual(self.ok("candidate_inspect", {"candidate_id": target},
                                 self.env.tokens["proposer"])["id"], target)
        foreign = self.refused("candidate_inspect", {"candidate_id": target},
                               self.env.tokens["proposer_two"])
        absent = self.refused("candidate_inspect", {"candidate_id": "candidate-" + "0" * 64},
                              self.env.tokens["proposer_two"])
        self.assertTrue(foreign == "not_found" or foreign.endswith(": not_found"))
        self.assertTrue(absent == "not_found" or absent.endswith(": not_found"))
        self.assertEqual(self.ok("candidate_list", {}, self.env.tokens["proposer_two"])["candidates"], [])
        self.assertEqual(len(self.ok("candidate_list", {}, self.env.tokens["proposer"])["candidates"]), 1)

    def test_exact_approval_creates_one_memory_and_exact_replay_adds_no_duplicate(self):
        candidate, digest = self.propose("The protected release codename is Cobalt Lantern.")
        target = candidate["id"]
        self.assertEqual(self.env.authority_backend.documents, {})
        preview = self.preview(target)
        for field in ("version", "operation", "namespace", "workspace", "scope", "target",
                      "candidate_id", "revision", "candidate_revision_sha256", "content_sha256",
                      "confirmation_sha256", "owner_actor", "memory_id", "authority_expected_revision",
                      "source", "category", "reviewer_principal_id", "expires_at",
                      "review_envelope_sha256"):
            self.assertIn(field, preview)
        self.assertEqual(preview["operation"], "candidate_review_approve")
        self.assertEqual(preview["scope"], {"namespace": "synthetic", "workspace": "protected"})
        self.assertEqual(preview["target"], target)
        self.assertEqual(preview["revision"], 1)
        self.assertEqual(preview["owner_actor"], self.env.records["proposer"]["principal_id"])
        self.assertEqual(preview["reviewer_principal_id"],
                         self.env.records["reviewer"]["principal_id"])
        self.assertEqual(preview["confirmation_sha256"], digest)
        self.assertEqual(preview["memory_id"],
                         self.env.authority.request_ident("candidate-promotion:" + target))
        self.assertEqual(preview["authority_expected_revision"], 0)
        self.assertRegex(preview["review_envelope_sha256"], r"^[0-9a-f]{64}$")

        before = self.env.report()
        for overrides in ({"confirmed_content_sha256": "0" * 64},
                          {"expected_revision": 2},
                          {"review_envelope_sha256": "0" * 64}):
            with self.subTest(overrides=overrides):
                args = self.approval(preview, digest, **overrides)
                if "review_envelope_sha256" in overrides:
                    args["confirmed_content_sha256"] = digest
                self.refused("candidate_review_approve", args, self.env.tokens["reviewer"], "conflict")
        self.refused("candidate_review_approve", self.approval(preview, digest),
                     self.env.tokens["reviewer_two"], "conflict")
        self.assertEqual(self.env.report(), before)

        approved = self.ok("candidate_review_approve", self.approval(preview, digest),
                           self.env.tokens["reviewer"])
        self.assertEqual((approved["status"], approved["authority_status"]), ("approved", "active"))
        self.assertEqual(approved["memory_id"], preview["memory_id"])
        self.assertEqual(approved["replayed"], False)
        self.assertEqual(approved["review_event"]["actor"], self.env.records["reviewer"]["principal_id"])
        self.assertEqual(approved["review_event"]["request_id"], "approve-once")
        self.assertEqual(self.env.authority.inspect(preview["memory_id"])["content"],
                         "The protected release codename is Cobalt Lantern.")
        final_candidate = self.env.aggregate.get(target)
        self.assertEqual((final_candidate["status"], final_candidate["revision"]), ("reviewed", 2))
        self.assertEqual(len(final_candidate["audit"]), 1)
        self.assertEqual(final_candidate["audit"][0]["actor"],
                         self.env.records["reviewer"]["principal_id"])
        decision_events = [event for event in self.env.audit.read()
                           if event["operation"] == "candidate_review_approve"]
        self.assertEqual(len(decision_events), 1)
        self.assertEqual(decision_events[0]["principal"], self.env.records["reviewer"]["principal_id"])
        self.assertEqual(decision_events[0]["outcome"], "confirmed")
        self.assertEqual(decision_events[0]["details"]["candidate_id"], target)
        self.assertEqual(decision_events[0]["details"]["memory_id"], preview["memory_id"])
        self.assertEqual(decision_events[0]["details"]["review_event_id"],
                         approved["review_event"]["id"])
        self.assertEqual(decision_events[0]["details"]["review_envelope_sha256"],
                         preview["review_envelope_sha256"])
        committed = self.env.report()

        # Exact request retry is an idempotent replay: no candidate/memory/audit write.
        replay = self.ok("candidate_review_approve", self.approval(preview, digest),
                         self.env.tokens["reviewer"])
        self.assertEqual((replay["status"], replay["memory_id"], replay["replayed"]),
                         ("approved", preview["memory_id"], True))
        self.assertEqual(self.env.report(), committed)
        recovered = self.ok("candidate_recover", self.approval(preview, digest),
                            self.env.tokens["reviewer"])
        self.assertEqual((recovered["memory_id"], recovered["replayed"]),
                         (preview["memory_id"], True))
        self.assertEqual(self.env.report(), committed)
        # A fresh request id or another reviewer cannot repeat/reverse the decision.
        self.refused("candidate_review_approve", self.approval(preview, digest, "approve-fresh"),
                     self.env.tokens["reviewer"], "conflict")
        self.refused("candidate_review_approve", self.approval(preview, digest),
                     self.env.tokens["reviewer_two"], "conflict")
        self.assertEqual(self.env.report(), committed)

    def test_stale_revision_changed_content_scope_and_target_swap_are_refused(self):
        candidate, digest = self.propose("The stale-binding proposal names Amber Compass.")
        target = candidate["id"]
        preview = self.preview(target)
        other, other_digest = self.propose("A different protected proposal.", token="proposer_two")
        before = self.env.report()
        # Swapping the target under another proposal's exact envelope fails closed.
        self.refused("candidate_review_approve", self.approval(preview, digest, "swap-target",
                                                                candidate_id=other["id"]),
                     self.env.tokens["reviewer"], "conflict")
        self.assertEqual(self.env.report(), before)
        # Mutating the candidate revision/content makes the old preview stale.
        self.env.aggregate.update(target, expected_revision=1,
                                  changes={"content": "Tampered content.", "confirmation_sha256": digest},
                                  request_id="mutate-candidate")
        stale = self.env.report()
        self.refused("candidate_review_approve", self.approval(preview, digest),
                     self.env.tokens["reviewer"], "conflict")
        self.assertEqual(self.env.report(), stale)
        self.assertEqual(self.env.authority_backend.documents, {})
        self.assertEqual(
            [event for event in self.env.audit.read()
             if event["operation"] == "candidate_review_approve"], [])

    def test_expired_preview_and_revoked_or_expired_live_grant_fail_closed(self):
        candidate, digest = self.propose("The expiry observation names Silver Compass.")
        target = candidate["id"]
        preview = self.preview(target)
        expires = datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))
        before = self.env.report()
        with patch("palimpsest.opensearch_protected_review._utcnow",
                   return_value=expires + timedelta(seconds=1)):
            self.refused("candidate_review_approve", self.approval(preview, digest),
                         self.env.tokens["reviewer"], "conflict")
        self.assertEqual(self.env.report(), before)

        # Live grant revocation and revocation of the credential both deny.
        self.env.registry.revoke_capability(
            self.env.records["reviewer"]["principal_id"], "proposal_review")
        self.refused("candidate_review_approve", self.approval(preview, digest),
                     self.env.tokens["reviewer"], "request_denied")
        self.refused("candidate_review_preview", {"candidate_id": target},
                     self.env.tokens["reviewer"], "request_denied")
        self.assertEqual(self.env.report(), before)
        admin = self.env.principal("admin")
        self.env.registry.revoke(self.env.records["reviewer_two"]["credential_id"], actor=admin)
        status, _ = self.raw_rpc("candidate_review_preview", {"candidate_id": target},
                                 self.env.tokens["reviewer_two"])
        self.assertEqual(status, 401)

        # A grant that expires between authentication and the decision is denied
        # even though the cached Principal still carries the capability.
        expiry = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
        expiring = self.env.registry.provision_protected(
            "expiring-reviewer", "synthetic", self.env.workspace, "proposal_review",
            expires_at=expiry)
        expiring_proposer = self.env.registry.provision_protected(
            "expiring-proposer", "synthetic", self.env.workspace, "proposal_submit")
        captured = self.ok("candidate_capture", {
            "turn_id": "expiring-turn", "content": "source", "facts": ["Expiring grant proposal."],
            "request_id": "expiring-capture",
        }, expiring_proposer["token"])["candidates"][0]
        expiring_preview = self.ok("candidate_review_preview", {
            "candidate_id": captured["id"], "operation": "candidate_review_approve",
        }, expiring["token"])
        stale_principal = self.env.registry.authenticate(expiring["token"],
                                                         workspace=self.env.workspace)
        expired_now = datetime.fromisoformat(expiry.replace("Z", "+00:00")) + timedelta(seconds=1)
        before_expiry = self.env.report()
        with patch("palimpsest.opensearch_credentials._utcnow", return_value=expired_now):
            with self.assertRaises(RequestDenied):
                self.env.registry.require_live_protected_capability(stale_principal, "proposal_review")
            self.refused("candidate_review_approve", self.approval(
                expiring_preview, captured["confirmation_sha256"], "expired-grant"),
                expiring["token"], "request_denied")
        self.assertEqual(self.env.report(), before_expiry)

    def test_protected_reject_is_envelope_bound_attributed_and_replay_safe(self):
        candidate, digest = self.propose("The rejection proposal names Ivory Lantern.")
        target = candidate["id"]
        approve_preview = self.preview(target)
        self.refused("candidate_reject", {
            "candidate_id": target, "request_id": "reject-wrong-op",
            "review_envelope_sha256": approve_preview["review_envelope_sha256"],
            "expected_revision": approve_preview["revision"],
        }, self.env.tokens["reviewer"], "conflict")
        preview = self.preview(target, operation="candidate_review_reject")
        self.assertEqual(preview["operation"], "candidate_review_reject")
        before = self.env.report()
        self.refused("candidate_reject", {
            "candidate_id": target, "request_id": "reject-stale",
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_revision": preview["revision"] + 1,
        }, self.env.tokens["reviewer"], "conflict")
        self.assertEqual(self.env.report(), before)
        args = {
            "candidate_id": target, "request_id": "reject-once",
            "review_envelope_sha256": preview["review_envelope_sha256"],
            "expected_revision": preview["revision"],
            "reason": "Not approved for this protected workspace.",
        }
        rejected = self.ok("candidate_reject", args, self.env.tokens["reviewer"])
        self.assertEqual((rejected["status"], rejected["replayed"]), ("rejected", False))
        self.assertEqual(rejected["review_event"]["actor"],
                         self.env.records["reviewer"]["principal_id"])
        final_row = self.env.aggregate.get(target)
        self.assertEqual((final_row["status"], final_row["revision"]), ("reviewed", 2))
        self.assertEqual(final_row["payload"]["decision"], "rejected")
        self.assertEqual(final_row["payload"]["rejection_actor"],
                         self.env.records["reviewer"]["principal_id"])
        self.assertEqual(final_row["payload"]["rejection_reason"],
                         "Not approved for this protected workspace.")
        self.assertEqual(len(final_row["audit"]), 1)
        self.assertEqual(final_row["audit"][0]["actor"],
                         self.env.records["reviewer"]["principal_id"])
        self.assertEqual(self.env.authority_backend.documents, {})
        denied_events = [event for event in self.env.audit.read()
                         if event["operation"] == "candidate_reject"]
        self.assertEqual(len(denied_events), 1)
        self.assertEqual(denied_events[0]["principal"],
                         self.env.records["reviewer"]["principal_id"])
        listed = self.ok("candidate_list", {"state": "rejected"}, self.env.tokens["reviewer"])
        self.assertEqual([row["id"] for row in listed["candidates"]], [target])
        self.assertEqual(listed["candidates"][0]["status"], "rejected")
        committed = self.env.report()
        replay = self.ok("candidate_reject", args, self.env.tokens["reviewer"])
        self.assertEqual(replay["replayed"], True)
        self.assertEqual(self.env.report(), committed)
        self.refused("candidate_reject", {**args, "reason": "Different reason."},
                     self.env.tokens["reviewer"], "conflict")
        self.assertEqual(self.env.report(), committed)

    def test_concurrent_exact_approvals_have_one_winner_and_one_audit_event(self):
        from palimpsest import opensearch_protected_review as protected_review

        candidate, digest = self.propose("The concurrent proposal names Onyx Compass.")
        target = candidate["id"]
        first = self.preview(target, token="reviewer")
        second = self.preview(target, token="reviewer_two")
        principals = [
            (self.env.principal("reviewer"), first, "reviewer-race-a"),
            (self.env.principal("reviewer_two"), second, "reviewer-race-b"),
        ]
        barrier = Barrier(2, timeout=10)

        def attempt(item):
            principal, preview, request_id = item
            barrier.wait()
            try:
                return protected_review.approve(
                    self.env.candidates, self.env.authority, target, digest,
                    preview["review_envelope_sha256"], preview["revision"], request_id,
                    principal,
                    lambda p, cap: self.env.registry.require_live_protected_capability(p, cap))
            except protected_review.ProtectedReviewRefusal as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, principals))
        winners = [outcome for outcome in outcomes if isinstance(outcome, dict)]
        losers = [outcome for outcome in outcomes if not isinstance(outcome, dict)]
        self.assertEqual(len(winners), 1, outcomes)
        self.assertEqual(losers, ["conflict"])
        final_row = self.env.aggregate.get(target)
        self.assertEqual((final_row["status"], len(final_row["audit"])), ("reviewed", 1))
        self.assertEqual(len(self.env.authority_backend.documents), 1)

    def test_alias_approval_and_legacy_mode_preserved(self):
        candidate, digest = self.propose("The alias proposal names Pewter Compass.")
        preview = self.preview(candidate["id"])
        approved = self.ok("candidate_approve", self.approval(preview, digest, "alias-approve"),
                           self.env.tokens["reviewer"])
        self.assertEqual((approved["status"], approved["authority_status"]), ("approved", "active"))
        tools = {tool["name"] for tool in self.client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + self.env.tokens["reader"],
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).json()["result"]["tools"]}
        self.assertTrue({"candidate_review_preview", "candidate_review_approve"} <= tools)

        legacy = ProtectedEnvironment(protected=False)
        legacy_client = self.enterContext(TestClient(
            legacy.app, base_url="http://127.0.0.1:15302", client=("127.0.0.1", 12345)))
        legacy_env = legacy

        def legacy_rpc(name, arguments, token):
            result = legacy_client.post("/mcp", headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer " + token,
            }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": name, "arguments": arguments}}).json()["result"]
            if not result.get("isError") and "structuredContent" not in result:
                result["structuredContent"] = json.loads(result["content"][0]["text"])
            return result

        legacy_tools = {tool["name"] for tool in legacy_client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + legacy_env.tokens["writer"],
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).json()["result"]["tools"]}
        self.assertNotIn("candidate_review_preview", legacy_tools)
        captured = legacy_rpc("candidate_capture", {
            "turn_id": "legacy-turn", "content": "source", "facts": ["Legacy shared-trust fact."],
            "request_id": "legacy-capture",
        }, legacy_env.tokens["writer"])
        self.assertFalse(captured.get("isError"), captured)
        candidate = captured["structuredContent"]["candidates"][0]
        approved = legacy_rpc("candidate_approve", {
            "candidate_id": candidate["id"],
            "confirmed_content_sha256": candidate["confirmation_sha256"],
            "request_id": "legacy-approve",
        }, legacy_env.tokens["writer"])
        self.assertFalse(approved.get("isError"), approved)
        self.assertEqual(approved["structuredContent"]["status"], "approved")
        self.assertEqual(len(legacy_env.authority_backend.documents), 1)
        remembered = legacy_rpc("memory_remember", {
            "content": "Legacy direct write.", "source": "probe",
        }, legacy_env.tokens["writer"])
        self.assertFalse(remembered.get("isError"), remembered)

    def raw_rpc(self, name, arguments, token):
        response = self.client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": name, "arguments": arguments}})
        return response.status_code, response.text


if __name__ == "__main__":
    unittest.main()
