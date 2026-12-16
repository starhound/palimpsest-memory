"""Server-side authority binding tests for the protected review dashboard.

These tests run against a real protected ``Service`` backed by a temporary
SQLite database.  They exercise only the server-side binding in
``adapters.protected_review_authority``: no HTTP server, browser, session or
CSRF handling lives here.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.protected_review_authority import Authority, ReviewError
from palimpsest.candidate_review import (
    _candidate_revision,
    _envelope_digest,
    _parse_utc,
)
from palimpsest.service import Service
from palimpsest.store import Store


PREVIEW_KEYS = {
    "proposal_id",
    "content",
    "source",
    "source_turn_id",
    "category",
    "proposer",
    "proposer_deployment",
    "project",
    "authority_id",
    "namespace",
    "workspace",
    "revision",
    "statement_sha256",
    "expires_at",
    "proposal_expires_at",
    "review_envelope_sha256",
}
RECEIPT_KEYS = {
    "proposal_id",
    "state",
    "event_id",
    "memory_id",
    "decided_at",
}


@contextmanager
def _sqlite(path):
    conn = sqlite3.connect(path)
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        conn.close()


@contextmanager
def authority_fixture():
    with tempfile.TemporaryDirectory() as root:
        db = Path(root) / "authority.sqlite3"
        namespace, workspace = "fixture/local", "alpha"
        store = Store(db, namespace, workspace)
        service = Service(store, require_principal=True, protected_review=True)
        registry = service.security
        records = {
            "reader": registry.provision("reader", "synthetic", workspace, role="agent"),
            "writer": registry.provision("writer", "synthetic", workspace, role="read-write"),
            "admin": registry.provision("admin", "synthetic", workspace, role="admin"),
            "proposer": registry.provision_protected(
                "proposer", "synthetic", workspace, "proposal_submit"),
            "proposer_two": registry.provision_protected(
                "proposer-two", "synthetic", workspace, "proposal_submit"),
            "reviewer": registry.provision_protected(
                "reviewer", "synthetic", workspace, "proposal_review"),
            "reviewer_two": registry.provision_protected(
                "reviewer-two", "synthetic", workspace, "proposal_review"),
        }
        authority = Authority(service, authority_id="authority-1",
                              project="project-alpha")
        yield {
            "root": Path(root),
            "db": db,
            "store": store,
            "service": service,
            "registry": registry,
            "records": records,
            "authority": authority,
            "namespace": namespace,
            "workspace": workspace,
        }


def _principal(fixture, name):
    record = fixture["records"][name]
    return fixture["service"].security.authenticate(
        record["token"], workspace=fixture["workspace"])


def _propose(fixture, text, *, source=None, name="proposer"):
    if source is None:
        source = "probe:protected:" + hashlib.sha256(
            text.encode("utf-8")).hexdigest()[:16]
    principal = _principal(fixture, name)
    proposed = fixture["service"].dispatch(
        "candidate_propose_batch",
        {
            "content": text,
            "source": source,
            "facts": [text],
            "category": "general",
            "session": "protected",
        },
        principal=principal,
    )
    if proposed.get("status") != "ok":
        raise AssertionError(proposed)
    candidate = proposed["candidates"][0]
    digest = hashlib.sha256(candidate["content"].encode("utf-8")).hexdigest()
    return candidate, digest


def _tables(db):
    with _sqlite(db) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }


def _count(db, table):
    with _sqlite(db) as conn:
        return conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]


class AuthorityBindingTests(unittest.TestCase):
    def test_constructor_binds_only_a_protected_service(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root) / "legacy.sqlite3", "fixture/local", "alpha")
            legacy = Service(store, require_principal=True, protected_review=False)
            with self.assertRaises(ValueError):
                Authority(legacy, authority_id="authority-1", project="project-alpha")
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            self.assertEqual(authority.authority_id, "authority-1")
            self.assertEqual(authority.project, "project-alpha")
            self.assertEqual(authority.namespace, fixture["namespace"])
            self.assertEqual(authority.workspace, fixture["workspace"])
            for bad in (None, "", " ", "has space", "line\nbreak"):
                with self.subTest(authority_id=bad):
                    with self.assertRaises(ValueError):
                        Authority(fixture["service"], authority_id=bad,
                                  project="project-alpha")
                with self.subTest(project=bad):
                    with self.assertRaises(ValueError):
                        Authority(fixture["service"], authority_id="authority-1",
                                  project=bad)

    def test_review_error_exposes_only_status_and_code(self):
        error = ReviewError(409, "conflict")
        self.assertEqual(error.status, 409)
        self.assertEqual(error.code, "conflict")
        self.assertEqual(str(error), "conflict")
        self.assertNotIn("conflict", error.args[:0])

    def test_authenticate_requires_live_review_capability_only(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            self.assertEqual(reviewer.principal_id,
                             fixture["records"]["reviewer"]["principal_id"])
            self.assertIn("proposal_review", reviewer.capabilities)
            self.assertNotIn("proposal_submit", reviewer.capabilities)

            # Proposer, generic writer and admin credentials are not reviewers.
            for name in ("proposer", "writer", "admin", "reader"):
                with self.subTest(credential=name):
                    with self.assertRaises(ReviewError) as raised:
                        authority.authenticate(fixture["records"][name]["token"])
                    self.assertEqual((raised.exception.status, raised.exception.code),
                                     (403, "request_denied"))

            # Invalid or missing tokens are uniformly unauthenticated.
            for token in ("invalid", "", None, 123):
                with self.subTest(token=token):
                    with self.assertRaises(ReviewError) as raised:
                        authority.authenticate(token)
                    self.assertEqual((raised.exception.status, raised.exception.code),
                                     (401, "unauthenticated"))

            # A live grant revocation wins even against a formerly cached token.
            registry = fixture["registry"]
            reviewer_id = fixture["records"]["reviewer"]["principal_id"]
            registry.revoke_capability(reviewer_id, "proposal_review")
            with self.assertRaises(ReviewError) as raised:
                authority.authenticate(fixture["records"]["reviewer"]["token"])
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (403, "request_denied"))

            # A revoked credential is unauthenticated, not merely forbidden.
            admin = _principal(fixture, "admin")
            registry.revoke(fixture["records"]["reviewer_two"]["credential_id"],
                            actor=admin)
            with self.assertRaises(ReviewError) as raised:
                authority.authenticate(fixture["records"]["reviewer_two"]["token"])
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (401, "unauthenticated"))

    def test_credential_from_another_workspace_fails_closed(self):
        with authority_fixture() as fixture:
            other_store = Store(fixture["db"], fixture["namespace"], "beta")
            other = Service(other_store, require_principal=True,
                            protected_review=True)
            foreign = other.security.provision_protected(
                "foreign-reviewer", "synthetic", "beta", "proposal_review")
            with self.assertRaises(ReviewError) as raised:
                fixture["authority"].authenticate(foreign["token"])
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (401, "unauthenticated"))

    def test_preview_binds_exact_content_revision_metadata_and_expiries(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            text = "  Exact proposal text keeps  two spaces and\nan exact newline.  "
            candidate, digest = _propose(fixture, text)
            cid = candidate["id"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])

            preview = authority.preview(reviewer, cid)
            self.assertEqual(set(preview), PREVIEW_KEYS)
            self.assertEqual(preview["proposal_id"], cid)
            self.assertEqual(preview["content"], candidate["content"])
            self.assertEqual(preview["content"], text)
            self.assertEqual(preview["statement_sha256"], digest)
            self.assertEqual(preview["source"], candidate["source"])
            self.assertEqual(preview["source_turn_id"], candidate["source_turn_id"])
            self.assertEqual(preview["category"], "general")
            self.assertEqual(preview["proposer"], "proposer")
            self.assertEqual(preview["proposer_deployment"], "synthetic")
            self.assertEqual(preview["project"], "project-alpha")
            self.assertEqual(preview["authority_id"], "authority-1")
            self.assertEqual(preview["namespace"], fixture["namespace"])
            self.assertEqual(preview["workspace"], fixture["workspace"])
            self.assertIsInstance(preview["expires_at"], str)
            self.assertIsInstance(preview["revision"], str)
            self.assertIsNone(preview["proposal_expires_at"])
            self.assertIsInstance(preview["review_envelope_sha256"], str)
            self.assertEqual(len(preview["review_envelope_sha256"]), 64)

            with fixture["store"].read_connection() as db:
                row = dict(db.execute(
                    "SELECT * FROM semantic_candidates WHERE id=? AND namespace=? "
                    "AND workspace=?", (cid, fixture["namespace"],
                                         fixture["workspace"])).fetchone())
                stored = db.execute(
                    "SELECT * FROM candidate_review_previews WHERE envelope_sha256=? "
                    "AND namespace=? AND workspace=?",
                    (preview["review_envelope_sha256"], fixture["namespace"],
                     fixture["workspace"])).fetchone()
                self.assertIsNotNone(stored)
                self.assertEqual(stored["candidate_id"], cid)
                self.assertEqual(stored["reviewer_principal_id"], reviewer.principal_id)
                self.assertEqual(stored["revision"], preview["revision"])
                self.assertEqual(stored["revision"], _candidate_revision(row))
                envelope = json.loads(stored["envelope_json"])
                self.assertEqual(_envelope_digest(envelope),
                                 preview["review_envelope_sha256"])
                self.assertEqual(envelope["statement_sha256"], digest)
                self.assertEqual(envelope["content_hash"],
                                 hashlib.sha256(row["content"].encode()).hexdigest())

            # Proposal expiry is exposed as its exact nullable authority string.
            expiring, expiring_digest = _propose(
                fixture, "Proposal with a future authority expiry.",
                source="probe:protected:future-expiry")
            with _sqlite(fixture["db"]) as conn:
                conn.execute(
                    "UPDATE semantic_candidates SET expires_at=? WHERE id=?",
                    ("2099-01-01T00:00:00.000Z", expiring["id"]))
            preview_two = authority.preview(reviewer, expiring["id"])
            self.assertEqual(preview_two["proposal_expires_at"],
                             "2099-01-01T00:00:00.000Z")
            self.assertEqual(preview_two["statement_sha256"], expiring_digest)
            self.assertIsInstance(preview_two["expires_at"], str)

    def test_preview_refuses_text_when_full_revision_no_longer_matches(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            original = fixture["service"].dispatch

            for index, (assignment, value) in enumerate((
                ("content", "TAMPERED TEXT MUST NOT BE RETURNED"),
                ("category", "changed-after-preview"),
                ("source", "changed:after:preview"),
            )):
                with self.subTest(field=assignment):
                    text = f"Exact text bound before authority change {index}."
                    candidate, _ = _propose(fixture, text)
                    cid = candidate["id"]

                    def tampering_dispatch(operation, args, principal=None,
                                           _field=assignment, _value=value,
                                           _cid=cid):
                        result = original(operation, args, principal=principal)
                        if operation == "candidate_review_preview":
                            with _sqlite(fixture["db"]) as conn:
                                conn.execute(
                                    f"UPDATE semantic_candidates SET {_field}=? "
                                    "WHERE id=?", (_value, _cid))
                        return result

                    with patch.object(fixture["service"], "dispatch",
                                      side_effect=tampering_dispatch):
                        with self.assertRaises(ReviewError) as raised:
                            authority.preview(reviewer, cid)
                    error = raised.exception
                    self.assertEqual((error.status, error.code), (409, "conflict"))
                    self.assertNotIn("TAMPERED", str(error))
                    self.assertNotIn(value, str(error))
                    self.assertNotIn(text, str(error))

    def test_preview_missing_and_out_of_scope_are_the_same_404(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            other_store = Store(fixture["db"], fixture["namespace"], "beta")
            other = Service(other_store, require_principal=True,
                            protected_review=True)
            other_proposer = other.security.provision_protected(
                "beta-proposer", "synthetic", "beta", "proposal_submit")
            proposed = other.dispatch(
                "candidate_propose_batch",
                {"content": "Beta scope private proposal.", "source": "probe:beta",
                 "facts": ["Beta scope private proposal."], "session": "beta"},
                principal=other.security.authenticate(
                    other_proposer["token"], workspace="beta"))
            foreign_id = proposed["candidates"][0]["id"]

            errors = []
            for proposal_id in (foreign_id, "00000000-0000-4000-8000-000000000000"):
                with self.subTest(proposal_id=proposal_id):
                    with self.assertRaises(ReviewError) as raised:
                        authority.preview(reviewer, proposal_id)
                    error = raised.exception
                    self.assertEqual((error.status, error.code), (404, "not_found"))
                    self.assertNotIn("Beta scope private proposal.", str(error))
                    errors.append((error.status, error.code, str(error)))
            self.assertEqual(errors[0], errors[1])

            # Receipt lookups use the same uniform 404 for absent and foreign.
            receipt_errors = []
            for proposal_id in (foreign_id, "00000000-0000-4000-8000-000000000000"):
                with self.assertRaises(ReviewError) as raised:
                    authority.receipt(reviewer, proposal_id)
                error = raised.exception
                self.assertEqual((error.status, error.code), (404, "not_found"))
                receipt_errors.append((error.status, error.code, str(error)))
            self.assertEqual(receipt_errors[0], receipt_errors[1])

    def test_decide_approval_exact_metadata_receipt_and_replay(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            text = "Approved exact statement creates one searchable memory."
            candidate, digest = _propose(fixture, text)
            cid = candidate["id"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            reviewer_two = authority.authenticate(
                fixture["records"]["reviewer_two"]["token"])
            proposer = _principal(fixture, "proposer")
            preview = authority.preview(reviewer, cid)

            # Source/category supplied in the preview dict cannot override the
            # exact authority metadata because decide omits them on approval.
            tampered = dict(preview, source="reviewer:override",
                            category="reviewer-override")
            receipt = authority.decide(
                reviewer, tampered, "approve", "approval-key-0001")
            self.assertEqual(set(receipt), RECEIPT_KEYS)
            self.assertEqual(receipt["proposal_id"], cid)
            self.assertEqual(receipt["state"], "approved")
            self.assertIsInstance(receipt["memory_id"], str)
            self.assertIsInstance(receipt["event_id"], str)
            self.assertIsInstance(receipt["decided_at"], str)

            with _sqlite(fixture["db"]) as conn:
                conn.row_factory = sqlite3.Row
                event = conn.execute(
                    "SELECT * FROM candidate_review_events WHERE candidate_id=?",
                    (cid,)).fetchone()
                self.assertIsNotNone(event)
                self.assertEqual(receipt["event_id"], event["id"])
                self.assertEqual(receipt["memory_id"], event["memory_id"])
                self.assertEqual(receipt["decided_at"], event["created_at"])
                memory = conn.execute(
                    "SELECT * FROM memories WHERE id=?",
                    (receipt["memory_id"],)).fetchone()
                self.assertEqual(memory["content"], text)
                self.assertEqual(memory["source"], candidate["source"])
                self.assertEqual(memory["category"], "general")
                self.assertEqual(memory["workspace"], fixture["workspace"])

            self.assertEqual(authority.receipt(reviewer, cid), receipt)
            with self.assertRaises(ReviewError) as raised:
                authority.receipt(reviewer_two, cid)
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (404, "not_found"))
            with self.assertRaises(ReviewError) as raised:
                authority.receipt(proposer, cid)
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (403, "request_denied"))

            # Exact idempotent retry and a fresh terminal repeat preserve the
            # immutable receipt without creating another memory or event.
            replay = authority.decide(
                reviewer, preview, "approve", "approval-key-0001")
            self.assertEqual(replay, receipt)
            fresh_repeat = authority.decide(
                reviewer, preview, "approve", "approval-key-different")
            self.assertEqual(fresh_repeat, receipt)

            # A different reviewer cannot use the preview or repeat the decision.
            with self.assertRaises(ReviewError) as raised:
                authority.decide(reviewer_two, preview, "approve",
                                 "approval-key-two")
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (409, "conflict"))

            self.assertEqual(_count(fixture["db"], "memories"), 1)
            self.assertEqual(_count(fixture["db"], "candidate_review_events"), 1)
            self.assertEqual(_count(fixture["db"], "promotion_events"), 1)

    def test_decide_reject_receipt_owner_and_no_memory(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            candidate, _ = _propose(fixture, "Rejected statement creates no memory.")
            cid = candidate["id"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            reviewer_two = authority.authenticate(
                fixture["records"]["reviewer_two"]["token"])
            proposer = _principal(fixture, "proposer")
            preview = authority.preview(reviewer, cid)

            receipt = authority.decide(
                reviewer, preview, "reject", "rejection-key-0001")
            self.assertEqual(set(receipt), RECEIPT_KEYS)
            self.assertEqual(receipt["proposal_id"], cid)
            self.assertEqual(receipt["state"], "rejected")
            self.assertIsNone(receipt["memory_id"])
            self.assertIsInstance(receipt["event_id"], str)
            self.assertIsInstance(receipt["decided_at"], str)

            with _sqlite(fixture["db"]) as conn:
                conn.row_factory = sqlite3.Row
                event = conn.execute(
                    "SELECT * FROM candidate_review_rejections WHERE candidate_id=?",
                    (cid,)).fetchone()
                self.assertIsNotNone(event)
                self.assertEqual(receipt["event_id"], event["id"])
                self.assertEqual(receipt["decided_at"], event["created_at"])
                self.assertEqual(event["reviewer_principal_id"],
                                 reviewer.principal_id)
                candidate_row = conn.execute(
                    "SELECT status,error FROM semantic_candidates WHERE id=?",
                    (cid,)).fetchone()
                self.assertEqual(candidate_row["status"], "rejected")

            self.assertEqual(authority.receipt(reviewer, cid), receipt)
            with self.assertRaises(ReviewError) as raised:
                authority.receipt(reviewer_two, cid)
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (404, "not_found"))
            with self.assertRaises(ReviewError) as raised:
                authority.receipt(proposer, cid)
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (403, "request_denied"))

            # Exact retry and fresh repeat are the same immutable receipt.
            self.assertEqual(
                authority.decide(reviewer, preview, "reject", "rejection-key-0001"),
                receipt)
            self.assertEqual(
                authority.decide(reviewer, preview, "reject",
                                 "rejection-key-different"),
                receipt)
            for decision in ("approve", "reject"):
                with self.subTest(foreign_decision=decision):
                    with self.assertRaises(ReviewError) as raised:
                        authority.decide(reviewer_two, preview, decision,
                                         "rejection-key-two-" + decision)
                    self.assertEqual((raised.exception.status,
                                      raised.exception.code), (409, "conflict"))
            self.assertEqual(_count(fixture["db"], "memories"), 0)
            self.assertEqual(_count(fixture["db"], "candidate_review_events"), 0)
            self.assertEqual(_count(fixture["db"], "promotion_events"), 0)

    def test_decide_reauthorizes_live_grant_and_credential(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            registry = fixture["registry"]
            admin = _principal(fixture, "admin")

            # Grant revocation after authentication/preview wins over the cached
            # Principal snapshot; nothing is mutated.
            candidate, _ = _propose(
                fixture, "Revoked grant must not approve this proposal.")
            cid = candidate["id"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            preview = authority.preview(reviewer, cid)
            registry.revoke_capability(
                fixture["records"]["reviewer"]["principal_id"], "proposal_review")
            with self.assertRaises(ReviewError) as raised:
                authority.decide(reviewer, preview, "approve", "revoked-key-0001")
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (403, "request_denied"))
            with _sqlite(fixture["db"]) as conn:
                row = conn.execute(
                    "SELECT status,memory_id FROM semantic_candidates WHERE id=?",
                    (cid,)).fetchone()
                self.assertEqual((row[0], row[1]), ("pending", None))
            self.assertEqual(_count(fixture["db"], "memories"), 0)
            self.assertEqual(_count(fixture["db"], "candidate_review_events"), 0)

            # Credential revocation after preview also denies the cached snapshot.
            candidate, _ = _propose(
                fixture, "Revoked credential must not approve this proposal.")
            cid_two = candidate["id"]
            reviewer_two = authority.authenticate(
                fixture["records"]["reviewer_two"]["token"])
            preview_two = authority.preview(reviewer_two, cid_two)
            registry.revoke(
                fixture["records"]["reviewer_two"]["credential_id"], actor=admin)
            with self.assertRaises(ReviewError) as raised:
                authority.decide(reviewer_two, preview_two, "reject",
                                 "revoked-key-0002")
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (403, "request_denied"))
            self.assertEqual(_count(fixture["db"], "memories"), 0)
            self.assertEqual(_count(fixture["db"], "candidate_review_rejections"), 0)

    def test_receipt_uses_live_grant_and_durable_principal_identity(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            registry = fixture["registry"]
            candidate, _ = _propose(
                fixture, "Durable principal receipt survives credential rotation.")
            cid = candidate["id"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            preview = authority.preview(reviewer, cid)
            receipt = authority.decide(
                reviewer, preview, "approve", "rotate-key-0001")
            self.assertEqual(authority.receipt(reviewer, cid), receipt)

            # Revocation hides even a prior receipt until permission is restored.
            registry.revoke_capability(reviewer.principal_id, "proposal_review")
            with self.assertRaises(ReviewError) as raised:
                authority.receipt(reviewer, cid)
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (403, "request_denied"))
            registry.grant_capability(reviewer.principal_id, "proposal_review")
            self.assertEqual(authority.receipt(reviewer, cid), receipt)

            # Credential rotation keeps the same durable principal identity; the
            # new credential sees the same approval receipt, the old one does not.
            admin = _principal(fixture, "admin")
            rotated = registry.rotate(
                fixture["records"]["reviewer"]["credential_id"], actor=admin)
            rotated_principal = authority.authenticate(rotated["token"])
            self.assertEqual(rotated_principal.principal_id, reviewer.principal_id)
            self.assertEqual(authority.receipt(rotated_principal, cid), receipt)
            with self.assertRaises(ReviewError) as raised:
                authority.receipt(reviewer, cid)
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (403, "request_denied"))
            with self.assertRaises(ReviewError) as raised:
                authority.authenticate(fixture["records"]["reviewer"]["token"])
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (401, "unauthenticated"))

            # Rejection receipts are matched by durable reviewer principal ID
            # and survive the same credential rotation.
            rejected_candidate, _ = _propose(
                fixture, "Rejected durable principal receipt survives rotation.")
            rejected_id = rejected_candidate["id"]
            reviewer_two = authority.authenticate(
                fixture["records"]["reviewer_two"]["token"])
            reject_preview = authority.preview(reviewer_two, rejected_id)
            reject_receipt = authority.decide(
                reviewer_two, reject_preview, "reject", "rotate-key-0002")
            rotated_two = registry.rotate(
                fixture["records"]["reviewer_two"]["credential_id"], actor=admin)
            rotated_two_principal = authority.authenticate(rotated_two["token"])
            self.assertEqual(rotated_two_principal.principal_id,
                             reviewer_two.principal_id)
            self.assertEqual(authority.receipt(rotated_two_principal, rejected_id),
                             reject_receipt)

    def test_receipt_projection_requires_no_schema_or_ddl(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            before = _tables(fixture["db"])
            self.assertNotIn("candidate_review_events", before)
            self.assertNotIn("candidate_review_rejections", before)
            with self.assertRaises(ReviewError) as raised:
                authority.receipt(reviewer, "00000000-0000-4000-8000-000000000000")
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (404, "not_found"))
            self.assertEqual(_tables(fixture["db"]), before)

    def test_same_millisecond_preview_digest_collision_characterization(self):
        """Two reviewers previewing in the same millisecond collide in core.

        The authority's immutable preview table is keyed only by the envelope
        digest, and that envelope excludes reviewer identity while truncating
        expiry to milliseconds.  The first writer owns the row; the second
        reviewer receives the same digest but cannot decide with it.  The
        accepted core is intentionally not modified; this binding refuses to
        hand out a colliding preview and fails closed with conflict.
        """
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            service = fixture["service"]
            candidate, digest = _propose(
                fixture, "Same millisecond preview collision characterization.")
            cid = candidate["id"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            reviewer_two = authority.authenticate(
                fixture["records"]["reviewer_two"]["token"])
            frozen = datetime(2026, 12, 16, 12, 0, 0, 123000, tzinfo=timezone.utc)
            with patch("palimpsest.candidate_review._utcnow", return_value=frozen):
                preview_one = authority.preview(reviewer, cid)
                raw_second = service.dispatch(
                    "candidate_review_preview", {"id": cid},
                    principal=reviewer_two)
                self.assertEqual(
                    preview_one["review_envelope_sha256"],
                    raw_second["review_envelope_sha256"])
                with fixture["store"].read_connection() as db:
                    row = db.execute(
                        "SELECT reviewer_principal_id FROM candidate_review_previews "
                        "WHERE envelope_sha256=?",
                        (preview_one["review_envelope_sha256"],)).fetchone()
                    self.assertEqual(row["reviewer_principal_id"],
                                     reviewer.principal_id)
                # The wrapper will not return a preview whose persisted row is
                # owned by another reviewer; with the frozen clock it cannot mint
                # an independent digest, so it fails closed.
                with self.assertRaises(ReviewError) as raised:
                    authority.preview(reviewer_two, cid)
                self.assertEqual((raised.exception.status, raised.exception.code),
                                 (409, "conflict"))
                # The second reviewer also cannot decide with the collided digest.
                with self.assertRaises(ReviewError) as raised:
                    authority.decide(reviewer_two, preview_one, "approve",
                                     "collision-key-two")
                self.assertEqual((raised.exception.status, raised.exception.code),
                                 (409, "conflict"))
                # The first reviewer still owns the exact preview and succeeds.
                receipt = authority.decide(
                    reviewer, preview_one, "approve", "collision-key-one")
                self.assertEqual(receipt["state"], "approved")
                self.assertEqual(_count(fixture["db"], "memories"), 1)
                self.assertEqual(digest, preview_one["statement_sha256"])

    def test_decide_rejects_tampered_stale_expired_and_malformed(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            candidate, digest = _propose(
                fixture, "Decision envelope and expiry checks remain exact.")
            cid = candidate["id"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            preview = authority.preview(reviewer, cid)

            # Malformed wrapper arguments are scrubbed invalid_request.
            malformed_calls = [
                lambda: authority.preview(reviewer, None),
                lambda: authority.preview(None, cid),
                lambda: authority.preview({"not": "a principal"}, cid),
                lambda: authority.decide(reviewer, None, "approve", "key-0001"),
                lambda: authority.decide(reviewer, preview, "maybe", "key-0001"),
                lambda: authority.decide(reviewer, preview, "approve", ""),
                lambda: authority.decide(reviewer, preview, "approve", " "),
                lambda: authority.decide(
                    reviewer, {k: v for k, v in preview.items()
                               if k != "review_envelope_sha256"},
                    "approve", "key-0001"),
                lambda: authority.decide(
                    reviewer, dict(preview, project="project-other"),
                    "approve", "key-0001"),
                lambda: authority.decide(
                    reviewer, dict(preview, authority_id="authority-other"),
                    "approve", "key-0001"),
                lambda: authority.decide(
                    reviewer, dict(preview, namespace="fixture/other"),
                    "approve", "key-0001"),
                lambda: authority.decide(
                    reviewer, dict(preview, workspace="beta"),
                    "approve", "key-0001"),
            ]
            expected_statuses = [400, 401, 401, 400, 400, 400, 400, 400,
                                 404, 404, 404, 404]
            for index, (call, status) in enumerate(zip(malformed_calls,
                                                       expected_statuses)):
                with self.subTest(case=index):
                    with self.assertRaises(ReviewError) as raised:
                        call()
                    self.assertEqual(raised.exception.status, status)
                    expected_code = {
                        400: "invalid_request", 401: "unauthenticated",
                        404: "not_found",
                    }[status]
                    self.assertEqual(raised.exception.code, expected_code)

            # Exact envelope integrity failures map to conflict without mutation.
            for field, value in (
                ("review_envelope_sha256", "0" * 64),
                ("revision", "0" * 64),
                ("statement_sha256", "0" * 64),
            ):
                with self.subTest(field=field):
                    with self.assertRaises(ReviewError) as raised:
                        authority.decide(reviewer, dict(preview, **{field: value}),
                                         "approve", f"stale-key-{field}")
                    self.assertEqual((raised.exception.status, raised.exception.code),
                                     (409, "conflict"))

            # Expiry is enforced by the authority decision transaction's clock.
            expires = _parse_utc(preview["expires_at"])
            with patch("palimpsest.candidate_review._utcnow",
                       return_value=expires + timedelta(seconds=1)):
                with self.assertRaises(ReviewError) as raised:
                    authority.decide(reviewer, preview, "approve",
                                     "expired-key-0001")
            self.assertEqual((raised.exception.status, raised.exception.code),
                             (409, "conflict"))
            with _sqlite(fixture["db"]) as conn:
                row = conn.execute(
                    "SELECT status,memory_id FROM semantic_candidates WHERE id=?",
                    (cid,)).fetchone()
                self.assertEqual((row[0], row[1]), ("pending", None))
            self.assertEqual(_count(fixture["db"], "memories"), 0)
            self.assertEqual(digest, preview["statement_sha256"])

    def test_outage_errors_are_scrubbed_to_unavailable(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            candidate, _ = _propose(fixture, "Outage scrubbing exact statement.")
            cid = candidate["id"]
            reviewer = authority.authenticate(fixture["records"]["reviewer"]["token"])
            preview = authority.preview(reviewer, cid)
            secret = "SECRET-DB-PATH-/tmp/authority.sqlite3-token=abc"

            for operation in ("preview", "decide"):
                with self.subTest(operation=operation):
                    with patch.object(fixture["service"], "dispatch",
                                      side_effect=RuntimeError(secret)):
                        with self.assertRaises(ReviewError) as raised:
                            if operation == "preview":
                                authority.preview(reviewer, cid)
                            else:
                                authority.decide(reviewer, preview, "approve",
                                                 "outage-key-0001")
                    error = raised.exception
                    self.assertEqual((error.status, error.code),
                                     (503, "unavailable"))
                    self.assertEqual(str(error), "unavailable")
                    self.assertNotIn(secret, str(error))
                    self.assertNotIn(secret, repr(error))
                    self.assertIsNone(error.__cause__)

            with patch.object(fixture["store"], "read_session",
                              side_effect=sqlite3.OperationalError(secret)):
                with self.assertRaises(ReviewError) as raised:
                    authority.receipt(reviewer, cid)
            error = raised.exception
            self.assertEqual((error.status, error.code), (503, "unavailable"))
            self.assertEqual(str(error), "unavailable")
            self.assertNotIn(secret, str(error))
            self.assertNotIn(secret, repr(error))
            self.assertIsNone(error.__cause__)

    def test_concurrent_reviewers_produce_at_most_one_memory(self):
        with authority_fixture() as fixture:
            authority = fixture["authority"]
            candidate, _ = _propose(
                fixture, "Concurrent reviewers race one exact proposal.")
            cid = candidate["id"]
            reviewer_one = authority.authenticate(
                fixture["records"]["reviewer"]["token"])
            reviewer_two = authority.authenticate(
                fixture["records"]["reviewer_two"]["token"])
            preview_one = authority.preview(reviewer_one, cid)
            preview_two = authority.preview(reviewer_two, cid)
            attempts = 0
            while (preview_two["review_envelope_sha256"]
                   == preview_one["review_envelope_sha256"] and attempts < 20):
                time.sleep(0.003)
                preview_two = authority.preview(reviewer_two, cid)
                attempts += 1
            self.assertNotEqual(preview_one["review_envelope_sha256"],
                                preview_two["review_envelope_sha256"])

            barrier = threading.Barrier(2)

            def decide(principal, preview, key):
                barrier.wait(timeout=5)
                try:
                    return ("ok", principal, authority.decide(
                        principal, preview, "approve", key))
                except ReviewError as error:
                    return ("error", (error.status, error.code))

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(decide, reviewer_one, preview_one, "race-key-one"),
                    pool.submit(decide, reviewer_two, preview_two, "race-key-two"),
                ]
                results = [future.result(timeout=15) for future in futures]

            successes = [(principal, value) for row in results
                         if row[0] == "ok"
                         for principal, value in [(row[1], row[2])]]
            failures = [value for kind, *rest in results if kind == "error"
                        for value in rest]
            self.assertEqual(len(successes), 1, results)
            self.assertEqual(failures, [(409, "conflict")])
            self.assertEqual(_count(fixture["db"], "memories"), 1)
            self.assertEqual(_count(fixture["db"], "candidate_review_events"), 1)
            self.assertEqual(_count(fixture["db"], "promotion_events"), 1)
            winner_principal, winner = successes[0]
            self.assertEqual(authority.receipt(winner_principal, cid), winner)


if __name__ == "__main__":
    unittest.main()
