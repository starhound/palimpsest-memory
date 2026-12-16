"""Regression tests for the independent PR29 protected-review findings.

Covers legacy preview non-persistence and classification, exact-envelope
protected rejection with immutable attribution, and replay semantics for
protected approval/rejection.  These tests are written to fail at the
parented baseline commit before the candidate fixes.
"""
import hashlib
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from contracts.operations import REGISTRY, ConflictError
from palimpsest.candidate_review import approve as review_approve
from palimpsest.service import Service
from palimpsest.store import Store
from tests.protected_review_fixture import protected_fixture
from tests.test_protected_review_authority import (
    _direct_service,
    _domain_state,
    _error,
    _exact_approval,
    _ok,
    _preview,
    _propose,
    _rpc,
)


def _conditional_tables(db):
    conn = sqlite3.connect(db)
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        candidates = [tuple(row) for row in conn.execute(
            "SELECT id,status,memory_id,error,content FROM semantic_candidates ORDER BY id")]
        previews = None
        rejections = None
        if 'candidate_review_previews' in tables:
            previews = conn.execute(
                "SELECT count(*) FROM candidate_review_previews").fetchone()[0]
        if 'candidate_review_rejections' in tables:
            rejections = conn.execute(
                "SELECT count(*) FROM candidate_review_rejections").fetchone()[0]
        return {"tables": tables, "candidates": candidates,
                "previews": previews, "rejections": rejections}
    finally:
        conn.close()


def _protected_state(db):
    state = _domain_state(db)
    state.update(_conditional_tables(db))
    return state


def _exact_rejection(preview, reason="Not approved for this workspace.", **overrides):
    args = {
        "id": preview["candidate_id"],
        "error": reason,
        "review_envelope_sha256": preview["review_envelope_sha256"],
        "expected_revision": preview["revision"],
    }
    args.update(overrides)
    return args


def _reject(endpoint, token, args):
    return _ok(endpoint, token, "semantic_candidate_reject", args)


class PreviewClassificationAndLegacyTests(unittest.TestCase):
    def test_preview_is_classified_mutating_and_not_read_only(self):
        spec = REGISTRY["candidate_review_preview"]
        self.assertTrue(spec.mutating)
        self.assertEqual(spec.permission, "write")
        self.assertTrue(spec.principal_required)
        try:
            import asyncio
            from adapters import palimpsest_mcp
            tools = asyncio.run(palimpsest_mcp.mcp.list_tools())
        except (ImportError, ModuleNotFoundError):
            self.skipTest("MCP extra unavailable")
        preview = next(t for t in tools if t.name == "candidate_review_preview")
        self.assertFalse(preview.annotations.readOnlyHint)

    def test_legacy_preview_is_nonpersisting_and_requires_write_role(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "legacy.sqlite3", namespace="ns", workspace="ws")
            service = Service(store, require_principal=True, protected_review=False)
            writer = service.security.provision(
                "writer", "synthetic", "ws", role="read-write")
            reader = service.security.provision(
                "reader", "synthetic", "ws", role="agent")
            writer_principal = service.security.authenticate(
                writer["token"], workspace="ws")
            reader_principal = service.security.authenticate(
                reader["token"], workspace="ws")
            proposed = service.dispatch(
                "candidate_propose_batch",
                {"content": "Legacy preview must stay nonpersisting.",
                 "source": "probe:legacy-preview",
                 "facts": ["Legacy preview must stay nonpersisting."]},
                principal=writer_principal)
            target = proposed["candidates"][0]["id"]
            before = _conditional_tables(str(Path(root) / "legacy.sqlite3"))
            self.assertNotIn("candidate_review_previews", before["tables"])

            preview = service.dispatch(
                "candidate_review_preview", {"id": target},
                principal=writer_principal)
            self.assertEqual(preview["candidate_id"], target)
            after = _conditional_tables(str(Path(root) / "legacy.sqlite3"))
            self.assertEqual(after["tables"], before["tables"],
                             "legacy preview must not create or use preview state")
            self.assertIsNone(after["previews"])
            self.assertEqual(after["candidates"], before["candidates"])

            with self.assertRaisesRegex(PermissionError, "insufficient role"):
                service.dispatch(
                    "candidate_review_preview", {"id": target},
                    principal=reader_principal)


class ProtectedRejectionBindingTests(unittest.TestCase):
    def test_protected_reject_requires_exact_current_envelope_and_records_attribution(self):
        with protected_fixture("alpha") as alpha:
            endpoint = alpha["endpoint"]
            text = "Reviewed rejection binds exact observation 5512."
            candidate, digest = _propose(alpha, text)
            target = candidate["id"]
            preview = _preview(endpoint, alpha["reviewer"], target)

            # Missing and mismatched envelopes never mutate the proposal.
            before = _protected_state(alpha["db"])
            _error(endpoint, alpha["reviewer"], "semantic_candidate_reject",
                   {"id": target, "error": "no envelope"}, "conflict")
            self.assertEqual(_protected_state(alpha["db"]), before)
            for override in (
                {"review_envelope_sha256": "0" * 64},
                {"expected_revision": "0" * 64},
            ):
                with self.subTest(override=override):
                    _error(endpoint, alpha["reviewer"], "semantic_candidate_reject",
                           _exact_rejection(preview, **override), "conflict")
                    self.assertEqual(_protected_state(alpha["db"]), before)

            # Another reviewer's valid preview is not this reviewer's envelope.
            other_preview = _preview(endpoint, alpha["reviewer_two"], target)
            before = _protected_state(alpha["db"])
            _error(endpoint, alpha["reviewer"], "semantic_candidate_reject",
                   _exact_rejection(other_preview), "conflict")
            self.assertEqual(_protected_state(alpha["db"]), before)

            # Exact current envelope rejects once with immutable reviewer attribution.
            request = _exact_rejection(preview, request_id="reject-exact-1")
            rejected = _reject(endpoint, alpha["reviewer"], request)
            self.assertEqual((rejected["status"], rejected["error"]),
                             ("rejected", "Not approved for this workspace."))
            self.assertEqual(rejected["replayed"], False)
            event = rejected["rejection_event"]
            self.assertEqual(event["actor"],
                             ["principal", "reviewer", "synthetic", "alpha"])
            self.assertEqual(event["reviewer_principal_id"],
                             alpha["records"]["reviewer"]["principal_id"])
            self.assertEqual(event["source_turn_id"], preview["source_turn_id"])
            self.assertEqual(event["statement_sha256"], digest)
            self.assertEqual(event["review_envelope_sha256"],
                             preview["review_envelope_sha256"])
            self.assertEqual(event["revision"], preview["revision"])
            self.assertEqual(event["reason"], "Not approved for this workspace.")
            self.assertTrue(event["id"])
            committed = _protected_state(alpha["db"])
            self.assertEqual(committed["rejections"], 1)
            self.assertEqual((committed["memories"], committed["promotions"],
                              committed["reviews"]), (0, 0, 0))
            with sqlite3.connect(alpha["db"]) as conn:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "UPDATE candidate_review_rejections SET reason='changed' "
                        "WHERE candidate_id=?", (target,))
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "DELETE FROM candidate_review_rejections WHERE candidate_id=?",
                        (target,))

            # Exact request_id retry returns the cached original response; it is
            # not a new decision.  The immutable event ID is the decision identity.
            exact_replay = _reject(endpoint, alpha["reviewer"], request)
            self.assertEqual(exact_replay["rejection_event"]["id"], event["id"])
            self.assertEqual(exact_replay["replayed"], False)
            self.assertEqual(_protected_state(alpha["db"]), committed)

            # A fresh repeat observes the same terminal decision and adds nothing.
            repeat = _reject(endpoint, alpha["reviewer"],
                             _exact_rejection(preview))
            self.assertEqual(repeat["rejection_event"]["id"], event["id"])
            self.assertEqual(repeat["replayed"], True)
            self.assertEqual(_protected_state(alpha["db"]), committed)

            # A different reason cannot replace the recorded decision.
            _error(endpoint, alpha["reviewer"], "semantic_candidate_reject",
                   _exact_rejection(preview, reason="A different reason."),
                   "conflict")
            self.assertEqual(_protected_state(alpha["db"]), committed)

    def test_protected_reject_refuses_expired_and_stale_envelopes(self):
        with protected_fixture("alpha") as alpha:
            endpoint = alpha["endpoint"]
            candidate, digest = _propose(
                alpha, "Reject envelope expiry observation 7318.")
            target = candidate["id"]
            preview = _preview(endpoint, alpha["reviewer"], target)
            direct = _direct_service(alpha)
            reviewer = direct.security.authenticate(
                alpha["reviewer"], workspace=alpha["workspace"])

            # Wall-clock expiry is enforced inside the rejection transaction.
            expires = datetime.fromisoformat(
                preview["expires_at"].replace("Z", "+00:00"))
            before = _protected_state(alpha["db"])
            with patch("palimpsest.candidate_review._utcnow",
                       return_value=expires + timedelta(seconds=1)):
                with self.assertRaises(ConflictError) as raised:
                    direct.store.candidate_reject(
                        target, error="Expired rejection attempt.",
                        principal=reviewer,
                        review_envelope_sha256=preview["review_envelope_sha256"],
                        expected_revision=preview["revision"])
            self.assertEqual(getattr(raised.exception, "code", None), "conflict")
            self.assertEqual(_protected_state(alpha["db"]), before)

            # A changed candidate revision invalidates the old envelope for reject.
            stale, stale_digest = _propose(
                alpha, "Stale revision rejection observation 9421.",
                source="probe:protected:stale-reject")
            stale_preview = _preview(endpoint, alpha["reviewer"], stale["id"])
            with sqlite3.connect(alpha["db"]) as conn:
                conn.execute(
                    "UPDATE semantic_candidates SET category='revised' WHERE id=?",
                    (stale["id"],))
            before = _protected_state(alpha["db"])
            _error(endpoint, alpha["reviewer"], "semantic_candidate_reject",
                   _exact_rejection(stale_preview), "conflict")
            self.assertEqual(_protected_state(alpha["db"]), before)

            # Live grant revocation still wins before lookup or envelope checks.
            direct.security.revoke_capability(
                alpha["records"]["reviewer"]["principal_id"], "proposal_review")
            with self.assertRaises(Exception) as raised:
                direct.store.candidate_reject(
                    target, error="Revoked rejection.",
                    principal=reviewer,
                    review_envelope_sha256=preview["review_envelope_sha256"],
                    expected_revision=preview["revision"])
            self.assertEqual(getattr(raised.exception, "code", None),
                             "request_denied")
            self.assertEqual(_protected_state(alpha["db"]), before)


class ApprovalReplaySemanticsTests(unittest.TestCase):
    def test_approval_and_rejection_replay_identity_is_immutable_event_id(self):
        with protected_fixture("alpha") as alpha:
            endpoint = alpha["endpoint"]
            candidate, digest = _propose(
                alpha, "Replay semantics observation 4187.")
            target = candidate["id"]
            preview = _preview(endpoint, alpha["reviewer"], target)
            request = _exact_approval(preview, digest, request_id="approve-replay-1")
            approved = _ok(endpoint, alpha["reviewer"],
                           "candidate_review_approve", request)
            self.assertEqual(approved["replayed"], False)
            event_id = approved["review_event"]["id"]
            memory_id = approved["memory_id"]
            committed = _protected_state(alpha["db"])

            # Cached exact replay keeps the original response's replayed=False;
            # never treat that flag or HTTP success as a fresh decision.
            exact = _ok(endpoint, alpha["reviewer"],
                        "candidate_review_approve", request)
            self.assertEqual(exact["replayed"], False)
            self.assertEqual(exact["review_event"]["id"], event_id)
            self.assertEqual(exact["memory_id"], memory_id)
            self.assertEqual(_protected_state(alpha["db"]), committed)

            repeat = _ok(endpoint, alpha["reviewer"],
                         "candidate_review_approve",
                         _exact_approval(preview, digest))
            self.assertEqual(repeat["replayed"], True)
            self.assertEqual(repeat["review_event"]["id"], event_id)
            self.assertEqual(_protected_state(alpha["db"]), committed)


if __name__ == "__main__":
    unittest.main()
