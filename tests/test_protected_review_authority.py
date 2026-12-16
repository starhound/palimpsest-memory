"""Real SQLite MCP authority tests for opt-in protected review.

These tests exercise the actual ``adapters.palimpsest_mcp_http`` process and
its SQLite authority.  Protected mode separates a proposal-only credential
from an independently authenticated project reviewer.  The fixture runs under
one OS user; it demonstrates authority checks, not OS or human identity
isolation.  Legacy shared-trust behavior is characterized separately and
remains the default outside protected mode.
"""
from contextlib import nullcontext
from datetime import datetime, timedelta
import hashlib
import http.client
import json
import sqlite3
import unittest
from unittest.mock import patch

from contracts.operations import ConflictError, RequestDenied
from palimpsest.candidate_review import approve as review_approve
from palimpsest.service import Service
from palimpsest.store import Store
from tests.protected_review_fixture import protected_fixture


def _rpc(endpoint, token, name, args):
    host_port = endpoint.split("://", 1)[1].split("/", 1)[0]
    host, port = host_port.split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": args}}
        conn.request("POST", "/mcp", json.dumps(body), {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        })
        response = conn.getresponse()
        raw = response.read().decode()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw
        return response.status, payload
    finally:
        conn.close()


def _ok(endpoint, token, name, args):
    status, response = _rpc(endpoint, token, name, args)
    if status != 200:
        raise AssertionError((status, response))
    result = response["result"]
    if result.get("isError"):
        raise AssertionError((name, response))
    return json.loads(result["content"][0]["text"])


def _error(endpoint, token, name, args, code):
    status, response = _rpc(endpoint, token, name, args)
    if status != 200:
        raise AssertionError((status, response))
    result = response["result"]
    if not result.get("isError"):
        raise AssertionError((name, response))
    text = result["content"][0]["text"]
    expected = json.dumps({"error": code}, separators=(",", ":"))
    if text != expected:
        raise AssertionError((text, expected, response))
    return response


def _http_error(endpoint, token, name, args, expected_status, expected_code):
    status, response = _rpc(endpoint, token, name, args)
    if status != expected_status:
        raise AssertionError((status, response))
    if response != {"error": expected_code}:
        raise AssertionError((response, expected_code))
    return response


def _domain_state(db):
    conn = sqlite3.connect(db)
    try:
        def count(table):
            try:
                return conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            except sqlite3.OperationalError:
                return 0

        return {
            "candidates": [tuple(row) for row in conn.execute(
                "SELECT id,status,memory_id,error,source,category,content "
                "FROM semantic_candidates ORDER BY id")],
            "memories": count("memories"),
            "promotions": count("promotion_events"),
            "reviews": count("candidate_review_events"),
            "source_turns": count("source_turns"),
        }
    finally:
        conn.close()


def _propose(fixture, text, source="probe:protected"):
    proposed = _ok(fixture["endpoint"], fixture["proposer"],
                   "candidate_propose_batch", {
                       "content": text, "source": source, "facts": [text],
                       "category": "general", "session": "protected",
                   })
    candidate = proposed["candidates"][0]
    digest = hashlib.sha256(candidate["content"].encode()).hexdigest()
    return candidate, digest


def _preview(endpoint, token, candidate_id):
    return _ok(endpoint, token, "candidate_review_preview", {"id": candidate_id})


def _exact_approval(preview, digest, **overrides):
    args = {
        "id": preview["candidate_id"],
        "confirmed_content_sha256": digest,
        "review_envelope_sha256": preview["review_envelope_sha256"],
        "expected_revision": preview["revision"],
    }
    args.update(overrides)
    return args


def _direct_service(alpha):
    return Service(Store(alpha["db"], alpha["namespace"], alpha["workspace"]),
                   require_principal=True, protected_review=True)


class ProtectedReviewAuthorityTests(unittest.TestCase):
    def test_exact_review_once_searchable_and_owner_scoped_status(self):
        with protected_fixture("alpha") as alpha:
            endpoint = alpha["endpoint"]
            text = "The protected release codename is Cobalt Lantern."
            candidate, digest = _propose(alpha, text)
            target_id = candidate["id"]

            own = _ok(endpoint, alpha["proposer"], "semantic_candidate_inspect",
                      {"id": target_id})
            self.assertEqual(own["status"], "pending")

            # Status is scoped to the exact proposal owner; another proposer and
            # an absent id get the same public semantic error.
            other = _error(endpoint, alpha["proposer_two"],
                           "semantic_candidate_inspect", {"id": target_id}, "not_found")
            absent = _error(endpoint, alpha["proposer_two"],
                            "semantic_candidate_inspect",
                            {"id": "00000000-0000-4000-8000-000000000000"}, "not_found")
            self.assertEqual(other["result"], absent["result"])
            listed = _ok(endpoint, alpha["proposer_two"], "semantic_candidate_list", {})
            self.assertEqual(listed["results"], [])
            reviewer_list = _ok(endpoint, alpha["reviewer"],
                                "semantic_candidate_list", {})
            self.assertEqual([row["id"] for row in reviewer_list["results"]], [target_id])

            # Stale digest fails without touching the proposal or creating memory.
            preview = _preview(endpoint, alpha["reviewer"], target_id)
            before = _domain_state(alpha["db"])
            _error(endpoint, alpha["reviewer"], "candidate_review_approve",
                   _exact_approval(preview, "0" * 64), "conflict")
            self.assertEqual(_domain_state(alpha["db"]), before)

            approval = _exact_approval(preview, digest, request_id="review-once")
            approved = _ok(endpoint, alpha["reviewer"], "candidate_review_approve",
                           approval)
            self.assertEqual(approved["status"], "approved")
            self.assertEqual(approved["replayed"], False)
            self.assertEqual(approved["review_event"]["actor"],
                             ["principal", "reviewer", "synthetic", "alpha"])
            self.assertEqual(approved["review_event"]["statement_sha256"], digest)
            memory_id = approved["memory_id"]

            # Exact retry and repeated confirmation do not create another memory.
            replay = _ok(endpoint, alpha["reviewer"], "candidate_review_approve",
                         approval)
            self.assertEqual((replay["memory_id"], replay["status"]),
                             (memory_id, "approved"))
            repeat = _ok(endpoint, alpha["reviewer"], "candidate_review_approve",
                         _exact_approval(preview, digest))
            self.assertEqual((repeat["memory_id"], repeat["replayed"]), (memory_id, True))
            self.assertEqual(_domain_state(alpha["db"])["memories"], 1)

            # A second reviewer cannot repeat or reverse a terminal decision.
            terminal = _domain_state(alpha["db"])
            _error(endpoint, alpha["reviewer_two"], "candidate_review_approve",
                   {"id": target_id, "confirmed_content_sha256": digest}, "conflict")
            self.assertEqual(_domain_state(alpha["db"]), terminal)

            found = _ok(endpoint, alpha["reader"], "memory_search",
                        {"query": "Cobalt Lantern", "limit": 5, "prefetch": False})
            self.assertEqual([row["content"] for row in found["results"]], [text])
            self.assertEqual(_domain_state(alpha["db"])["memories"], 1)

            owner_status = _ok(endpoint, alpha["proposer"],
                               "semantic_candidate_inspect", {"id": target_id})
            self.assertEqual(owner_status["status"], "approved")

    def test_revoked_capability_credential_and_cross_scope_fail_closed(self):
        from palimpsest.service import Service
        from palimpsest.store import Store

        with protected_fixture("alpha") as alpha:
            endpoint = alpha["endpoint"]
            candidate, digest = _propose(alpha, "Scoped revocation fact 4931.")
            target_id = candidate["id"]
            before = _domain_state(alpha["db"])

            # A credential valid in another authority workspace is refused at
            # authentication; a wrong-project grant is denied by capability.
            direct = Service(Store(alpha["db"], alpha["namespace"], alpha["workspace"]),
                             require_principal=True, protected_review=True)
            foreign = direct.security.provision_protected(
                "foreign-reviewer", "synthetic", "beta", "proposal_review")
            _http_error(endpoint, foreign["token"], "candidate_review_approve",
                        {"id": target_id, "confirmed_content_sha256": digest},
                        401, "unauthorized")

            wrong_scope = direct.security.provision(
                "wrong-scope-reviewer", "synthetic", alpha["workspace"], role="agent")
            direct.security.grant_capability(
                wrong_scope["principal_id"], "proposal_review",
                namespace="fixture/other", workspace=alpha["workspace"])
            _error(endpoint, wrong_scope["token"], "candidate_review_approve",
                   {"id": target_id, "confirmed_content_sha256": digest},
                   "request_denied")

            # Revoking the capability leaves the valid credential denied.
            direct.security.revoke_capability(
                alpha["records"]["reviewer_two"]["principal_id"], "proposal_review")
            _error(endpoint, alpha["reviewer_two"], "candidate_review_approve",
                   {"id": target_id, "confirmed_content_sha256": digest},
                   "request_denied")

            # Revoking the credential itself fails at authentication.
            admin = direct.security.authenticate(alpha["admin"],
                                                 workspace=alpha["workspace"])
            direct.security.revoke(
                alpha["records"]["reviewer"]["credential_id"], actor=admin)
            _http_error(endpoint, alpha["reviewer"], "candidate_review_approve",
                        {"id": target_id, "confirmed_content_sha256": digest},
                        401, "unauthorized")

            self.assertEqual(_domain_state(alpha["db"]), before)
            found = _ok(endpoint, alpha["reader"], "memory_search",
                        {"query": "Scoped revocation fact 4931.",
                         "limit": 5, "prefetch": False})
            self.assertEqual(found["results"], [])

    def test_proposer_and_reviewer_direct_mutation_paths_are_denied(self):
        with protected_fixture("alpha") as alpha:
            endpoint = alpha["endpoint"]
            candidate, digest = _propose(alpha, "Proposal pending direct-path probe.")
            target_id = candidate["id"]
            before = _domain_state(alpha["db"])

            proposer_attempts = [
                ("memory_remember", {"content": "direct write", "source": "probe"}),
                ("memory_correct", {"id": "missing", "content": "direct", "source": "probe"}),
                ("memory_forget", {"id": "missing"}),
                ("memory_search", {"query": "anything", "limit": 5}),
                ("semantic_candidate_enqueue", {"content": "direct", "source": "probe"}),
                ("semantic_candidate_approve", {"id": target_id}),
                ("semantic_candidate_reject", {"id": target_id}),
                ("semantic_candidate_retry", {"id": target_id}),
                ("candidate_review_approve",
                 {"id": target_id, "confirmed_content_sha256": digest}),
                ("memory_ingest_turn",
                 {"conversation_id": "c", "session_id": "s", "turn_id": "t",
                  "content": "direct turn"}),
                ("memory_session_promote",
                 {"session_id": "s", "content": "direct", "source": "probe"}),
                ("memory_preference_promote", {"id": "missing"}),
                ("memory_working_add",
                 {"session_id": "s", "content": "direct", "source": "probe"}),
            ]
            for name, args in proposer_attempts:
                with self.subTest(credential="proposer", tool=name):
                    _error(endpoint, alpha["proposer"], name, args, "request_denied")

            for name, args in [
                ("memory_remember", {"content": "writer direct", "source": "probe"}),
                ("candidate_propose_batch",
                 {"content": "writer proposal", "source": "probe:w",
                  "facts": ["writer proposal"]}),
                ("semantic_candidate_approve", {"id": target_id}),
                ("candidate_review_approve",
                 {"id": target_id, "confirmed_content_sha256": digest}),
            ]:
                with self.subTest(credential="writer", tool=name):
                    _error(endpoint, alpha["writer"], name, args, "request_denied")

            for name, args in [
                ("memory_remember", {"content": "reviewer direct", "source": "probe"}),
                ("semantic_candidate_enqueue", {"content": "reviewer direct", "source": "probe"}),
                ("candidate_propose_batch",
                 {"content": "reviewer proposal", "source": "probe:r",
                  "facts": ["reviewer proposal"]}),
            ]:
                with self.subTest(credential="reviewer", tool=name):
                    _error(endpoint, alpha["reviewer"], name, args, "request_denied")

            self.assertEqual(_domain_state(alpha["db"]), before)
            found = _ok(endpoint, alpha["reader"], "memory_search",
                        {"query": "direct", "limit": 5, "prefetch": False})
            self.assertEqual(found["results"], [])

    def test_revocation_wins_over_cached_reviewer_snapshot_inside_decision_transaction(self):
        with protected_fixture("alpha") as alpha:
            endpoint = alpha["endpoint"]
            candidate, digest = _propose(alpha, "Revocation race fact 7781.")
            target_id = candidate["id"]
            try:
                preview = _preview(endpoint, alpha["reviewer"], target_id)
            except AssertionError:
                preview = None
            direct = _direct_service(alpha)
            stale = direct.security.authenticate(alpha["reviewer"], workspace=alpha["workspace"])
            self.assertIn("proposal_review", stale.capabilities)
            # Commit the revocation after this Principal snapshot was loaded and
            # immediately before the serialized decision write transaction starts.
            direct.security.revoke_capability(
                alpha["records"]["reviewer"]["principal_id"], "proposal_review")
            before = _domain_state(alpha["db"])
            approval_kwargs = {} if preview is None else {
                "review_envelope_sha256": preview["review_envelope_sha256"],
                "expected_revision": preview["revision"],
            }

            with self.assertRaises(RequestDenied) as raised:
                review_approve(
                    direct.store, target_id, digest, principal=stale,
                    **approval_kwargs)
            self.assertEqual(getattr(raised.exception, "code", None), "request_denied")
            self.assertEqual(_domain_state(alpha["db"]), before)

            rejected = direct.security.authenticate(
                alpha["records"]["reviewer_two"]["token"],
                workspace=alpha["workspace"])
            direct.security.revoke_capability(
                alpha["records"]["reviewer_two"]["principal_id"], "proposal_review")
            with self.assertRaises(RequestDenied) as raised:
                direct.store.candidate_reject(target_id, error="revoked reviewer",
                                              principal=rejected)
            self.assertEqual(getattr(raised.exception, "code", None), "request_denied")
            self.assertEqual(_domain_state(alpha["db"]), before)
            found = _ok(endpoint, alpha["reader"], "memory_search",
                        {"query": "Revocation race fact 7781.", "limit": 5,
                         "prefetch": False})
            self.assertEqual(found["results"], [])

    def test_exact_review_envelope_rejects_stale_metadata_expiry_and_overrides(self):
        with protected_fixture("alpha") as alpha:
            endpoint = alpha["endpoint"]
            text = "The exact protected review envelope names Jade Compass."
            candidate, digest = _propose(alpha, text)
            target_id = candidate["id"]
            preview = _preview(endpoint, alpha["reviewer"], target_id)
            for field in ("candidate_id", "revision", "content_hash", "statement_sha256",
                          "receipt_content_hash", "source_turn_id", "writer",
                          "namespace", "workspace", "scope", "metadata",
                          "expires_at", "review_envelope_sha256"):
                self.assertIn(field, preview)
            self.assertEqual(preview["candidate_id"], target_id)
            self.assertEqual(preview["namespace"], alpha["namespace"])
            self.assertEqual(preview["workspace"], alpha["workspace"])
            self.assertEqual(preview["statement_sha256"], digest)
            self.assertEqual(preview["metadata"]["category"], "general")

            # Non-reviewer capabilities cannot mint a reviewer preview.
            _error(endpoint, alpha["proposer"], "candidate_review_preview",
                   {"id": target_id}, "request_denied")

            # A stale revision value or wrong envelope digest is refused without mutation.
            before = _domain_state(alpha["db"])
            _error(endpoint, alpha["reviewer"], "candidate_review_approve",
                   _exact_approval(preview, digest, expected_revision="0" * 64),
                   "conflict")
            self.assertEqual(_domain_state(alpha["db"]), before)
            _error(endpoint, alpha["reviewer"], "candidate_review_approve",
                   _exact_approval(preview, digest, review_envelope_sha256="0" * 64),
                   "conflict")
            self.assertEqual(_domain_state(alpha["db"]), before)

            # Reviewer-supplied source/category must equal the previewed values.
            for override in ({"source": "reviewer:override"},
                             {"category": "reviewer-override"}):
                with self.subTest(override=override):
                    _error(endpoint, alpha["reviewer"], "candidate_review_approve",
                           _exact_approval(preview, digest, **override), "conflict")
                    self.assertEqual(_domain_state(alpha["db"]), before)

            # Exact current revision approves exactly once and becomes searchable.
            approved = _ok(endpoint, alpha["reviewer"], "candidate_review_approve",
                           _exact_approval(preview, digest,
                                           source=preview["metadata"]["source"],
                                           category=preview["metadata"]["category"],
                                           request_id="exact-envelope-once"))
            self.assertEqual((approved["status"], approved["replayed"]), ("approved", False))
            memory_id = approved["memory_id"]
            replay = _ok(endpoint, alpha["reviewer"], "candidate_review_approve",
                         _exact_approval(preview, digest,
                                         source=preview["metadata"]["source"],
                                         category=preview["metadata"]["category"],
                                         request_id="exact-envelope-once"))
            self.assertEqual(replay["memory_id"], memory_id)
            self.assertEqual(_domain_state(alpha["db"])["memories"], 1)
            found = _ok(endpoint, alpha["reader"], "memory_search",
                        {"query": "Jade Compass", "limit": 5, "prefetch": False})
            self.assertEqual([row["content"] for row in found["results"]], [text])

            # A changed proposal revision invalidates the old preview envelope.
            stale_candidate, stale_digest = _propose(
                alpha, "Stale revision envelope notes Copper Kestrel.",
                source="probe:protected:stale")
            stale_preview = _preview(endpoint, alpha["reviewer"], stale_candidate["id"])
            with sqlite3.connect(alpha["db"]) as conn:
                conn.execute("UPDATE semantic_candidates SET proposed_scope='workspace' WHERE id=?",
                             (stale_candidate["id"],))
            before = _domain_state(alpha["db"])
            _error(endpoint, alpha["reviewer"], "candidate_review_approve",
                   _exact_approval(stale_preview, stale_digest), "conflict")
            self.assertEqual(_domain_state(alpha["db"]), before)

            # Revised reviewed metadata invalidates the old preview envelope.
            revised, revised_digest = _propose(
                alpha, "Revised metadata envelope notes Amber Rook.",
                source="probe:protected:revised")
            revised_preview = _preview(endpoint, alpha["reviewer"], revised["id"])
            with sqlite3.connect(alpha["db"]) as conn:
                conn.execute("UPDATE semantic_candidates SET category='revised' WHERE id=?",
                             (revised["id"],))
            before = _domain_state(alpha["db"])
            _error(endpoint, alpha["reviewer"], "candidate_review_approve",
                   _exact_approval(revised_preview, revised_digest), "conflict")
            self.assertEqual(_domain_state(alpha["db"]), before)

            # An expired preview is refused by the decision-time wall clock even
            # while the persisted proposal row is still pending.
            expiring, expiring_digest = _propose(
                alpha, "Expiring envelope notes Silver Meridian.",
                source="probe:protected:expiring")
            expiring_preview = _preview(endpoint, alpha["reviewer"], expiring["id"])
            direct = _direct_service(alpha)
            reviewer = direct.security.authenticate(alpha["reviewer"],
                                                    workspace=alpha["workspace"])
            expires = datetime.fromisoformat(
                expiring_preview["expires_at"].replace("Z", "+00:00"))
            before = _domain_state(alpha["db"])
            with patch("palimpsest.candidate_review._utcnow",
                       return_value=expires + timedelta(seconds=1)):
                with self.assertRaises(ConflictError) as raised:
                    review_approve(
                        direct.store, expiring["id"], expiring_digest,
                        review_envelope_sha256=expiring_preview["review_envelope_sha256"],
                        expected_revision=expiring_preview["revision"],
                        principal=reviewer)
            self.assertEqual(getattr(raised.exception, "code", None), "conflict")
            self.assertEqual(_domain_state(alpha["db"]), before)

    def test_expired_preview_clock_rejects_without_promoting(self):
        with protected_fixture("alpha") as alpha:
            endpoint = alpha["endpoint"]
            candidate, digest = _propose(
                alpha, "Expired preview clock fact 9042.",
                source="probe:protected:expired-clock")
            target_id = candidate["id"]
            try:
                preview = _preview(endpoint, alpha["reviewer"], target_id)
            except AssertionError:
                preview = None
            direct = _direct_service(alpha)
            reviewer = direct.security.authenticate(alpha["reviewer"],
                                                    workspace=alpha["workspace"])
            if preview is None:
                # Parent 1360bce has no preview operation and ignores the
                # proposal wall-clock expires_at while status is still pending.
                with sqlite3.connect(alpha["db"]) as conn:
                    conn.execute(
                        "UPDATE semantic_candidates SET expires_at="
                        "'2000-01-01T00:00:00.000Z' WHERE id=?", (target_id,))
                approval_kwargs = {}
                clock = nullcontext()
            else:
                expires = datetime.fromisoformat(
                    preview["expires_at"].replace("Z", "+00:00"))
                approval_kwargs = {
                    "review_envelope_sha256": preview["review_envelope_sha256"],
                    "expected_revision": preview["revision"],
                }
                clock = patch("palimpsest.candidate_review._utcnow",
                              return_value=expires + timedelta(seconds=1))
            before = _domain_state(alpha["db"])
            with clock:
                with self.assertRaises(ConflictError) as raised:
                    review_approve(direct.store, target_id, digest,
                                   principal=reviewer, **approval_kwargs)
            self.assertEqual(getattr(raised.exception, "code", None), "conflict")
            self.assertEqual(_domain_state(alpha["db"]), before)


if __name__ == "__main__":
    unittest.main()
