"""Server-side binding from the protected review dashboard to one authority project.

This module contains no HTTP server, browser session, CSRF, cookie or credential
custody code.  It wraps one real protected ``Service`` and binds it to one
trusted project plus the Service's exact ``(namespace, workspace)`` scope.

``authenticate`` resolves a reviewer principal and checks the live grant.
``preview`` uses the real protected preview operation and reads the exact
proposal content only after a full authority revision and envelope check.
``decide`` calls the real protected approve/reject operations, which re-read
live authorization inside their serialized write transaction.  ``receipt`` is a
read-only projection over the immutable review ledgers; it creates no schema.
Every public failure is a scrubbed :class:`ReviewError` carrying only a status
and a stable public code.
"""
from __future__ import annotations

import json
import sqlite3
import time
import unicodedata

from contracts.operations import (
    ConflictError,
    ContractError,
    ContractPermissionError,
    IdempotencyConflict,
    NotFoundError,
    RequestDenied,
)
from palimpsest import candidate_review
from palimpsest.ingestion import content_hash
from palimpsest.security import (
    AuthenticationError,
    SecurityError,
    require_live_protected_capability,
)
from palimpsest.source_turns import actor_key


_MAX_BOUND_TEXT = 512


class ReviewError(Exception):
    """A scrubbed public review refusal: exactly ``status`` and ``code``."""

    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(code)

    def __str__(self):
        return self.code

    def __repr__(self):
        return f"ReviewError({self.status!r}, {self.code!r})"


class _PreviewCollision(Exception):
    """Internal: the authority persisted this preview digest for another reviewer."""


def _valid_bound_text(value, name):
    if not isinstance(value, str) or not 1 <= len(value) <= _MAX_BOUND_TEXT:
        raise ValueError(f"{name} must be bounded text")
    if any(char.isspace() or unicodedata.category(char).startswith("C")
           for char in value):
        raise ValueError(f"{name} must be an opaque token")
    return value


def _raise_mapped(exc):
    """Translate authority failures into scrubbed public review errors."""
    if isinstance(exc, ReviewError):
        raise exc
    if isinstance(exc, AuthenticationError):
        raise ReviewError(401, "unauthenticated") from None
    if isinstance(exc, ContractPermissionError):
        raise ReviewError(401, "unauthenticated") from None
    if isinstance(exc, RequestDenied):
        raise ReviewError(403, "request_denied") from None
    if isinstance(exc, SecurityError):
        raise ReviewError(403, "request_denied") from None
    if isinstance(exc, (ConflictError, IdempotencyConflict)):
        raise ReviewError(409, "conflict") from None
    if isinstance(exc, (NotFoundError, KeyError)):
        raise ReviewError(404, "not_found") from None
    if isinstance(exc, PermissionError):
        # Authorized principal lacking visibility of the proposal, or absent
        # evidence fence: identical to a missing proposal.
        raise ReviewError(404, "not_found") from None
    if isinstance(exc, (sqlite3.Error, OSError)):
        raise ReviewError(503, "unavailable") from None
    if isinstance(exc, (ValueError, ContractError, TypeError)):
        raise ReviewError(400, "invalid_request") from None
    raise ReviewError(503, "unavailable") from None


def _require_principal_shape(principal):
    if principal is None:
        raise ReviewError(401, "unauthenticated")
    for field in ("principal_id", "credential_id", "agent", "deployment",
                  "workspace", "capabilities"):
        if not hasattr(principal, field):
            raise ReviewError(401, "unauthenticated")
    return principal


def _table_exists(db, name):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
    ).fetchone() is not None


class Authority:
    """Bind one trusted project to one protected Service's exact scope."""

    def __init__(self, service, *, authority_id: str, project: str):
        if service is None or not hasattr(service, "store") \
                or not hasattr(service, "security"):
            raise ValueError("a protected authority Service is required")
        if not bool(getattr(service, "protected_review", False)):
            raise ValueError("protected review Service is required")
        try:
            self.authority_id = _valid_bound_text(authority_id, "authority_id")
            self.project = _valid_bound_text(project, "project")
            namespace = service.store.namespace
            workspace = service.store.workspace
            _valid_bound_text(namespace, "namespace")
            _valid_bound_text(workspace, "workspace")
        except ValueError:
            raise
        self._service = service
        self._store = service.store
        # Bind the immutable server-side scope tuple; never caller-supplied.
        self.namespace = namespace
        self.workspace = workspace

    # -- authentication -------------------------------------------------
    def authenticate(self, token):
        """Return the server-side reviewer Principal for a live review grant."""
        try:
            with self._store.read_session():
                principal = self._service.security.authenticate(
                    token, workspace=self.workspace)
                cached = tuple(getattr(principal, "capabilities", ()) or ())
                if "proposal_review" not in cached or "proposal_submit" in cached:
                    raise RequestDenied("separate project reviewer required")
                with self._store.read_connection() as db:
                    require_live_protected_capability(
                        db, self._store, principal, "proposal_review")
                return principal
        except ReviewError:
            raise
        except Exception as exc:
            _raise_mapped(exc)

    # -- preview --------------------------------------------------------
    def _validate_envelope(self, envelope):
        if not isinstance(envelope, dict):
            raise ReviewError(503, "unavailable")
        required = (
            "candidate_id", "revision", "statement_sha256", "content_hash",
            "source_turn_id", "writer", "namespace", "workspace", "scope",
            "metadata", "claim_type", "expires_at", "review_envelope_sha256",
        )
        for key in required:
            if key not in envelope:
                raise ReviewError(503, "unavailable")
        for key in ("candidate_id", "revision", "statement_sha256",
                    "content_hash", "source_turn_id", "namespace", "workspace",
                    "scope", "expires_at", "review_envelope_sha256"):
            if not isinstance(envelope[key], str) or not envelope[key]:
                raise ReviewError(503, "unavailable")
        if envelope["claim_type"] is not None and not isinstance(
                envelope["claim_type"], str):
            raise ReviewError(503, "unavailable")
        if not isinstance(envelope["writer"], dict) \
                or not isinstance(envelope["metadata"], dict):
            raise ReviewError(503, "unavailable")
        if not isinstance(envelope["metadata"].get("source"), str) \
                or not isinstance(envelope["metadata"].get("category"), str):
            raise ReviewError(503, "unavailable")
        digest = envelope["review_envelope_sha256"]
        flat = {key: value for key, value in envelope.items()
                if key != "review_envelope_sha256"}
        if candidate_review._envelope_digest(flat) != digest:
            raise ReviewError(503, "unavailable")
        return flat

    def _read_bound_preview(self, principal, proposal_id, envelope):
        flat = self._validate_envelope(envelope)
        digest = envelope["review_envelope_sha256"]
        if flat["candidate_id"] != proposal_id:
            raise ReviewError(409, "conflict")
        if (flat["namespace"] != self.namespace
                or flat["workspace"] != self.workspace):
            raise ReviewError(409, "conflict")
        with self._store.read_session():
            with self._store.read_connection() as db:
                require_live_protected_capability(
                    db, self._store, principal, "proposal_review")
                row = db.execute(
                    "SELECT * FROM semantic_candidates WHERE id=? AND namespace=? "
                    "AND workspace=?",
                    (proposal_id, self.namespace, self.workspace)).fetchone()
                if row is None:
                    raise ReviewError(404, "not_found")
                stored = db.execute(
                    "SELECT * FROM candidate_review_previews WHERE envelope_sha256=? "
                    "AND namespace=? AND workspace=?",
                    (digest, self.namespace, self.workspace)).fetchone()
                if stored is None:
                    raise ReviewError(409, "conflict")
                if (stored["candidate_id"] != proposal_id
                        or stored["revision"] != flat["revision"]):
                    raise ReviewError(409, "conflict")
                if stored["reviewer_principal_id"] != principal.principal_id:
                    raise _PreviewCollision()
                try:
                    persisted = json.loads(stored["envelope_json"])
                except (TypeError, ValueError):
                    raise ReviewError(503, "unavailable") from None
                if (not isinstance(persisted, dict)
                        or candidate_review._envelope_digest(persisted) != digest
                        or persisted != flat):
                    raise ReviewError(409, "conflict")
                # Full authority revision check binds every trusted metadata
                # field (content, source, category, writer, scope, expiry...)
                # to the preview that was just inspected.
                if (candidate_review._candidate_revision(row)
                        != flat["revision"]):
                    raise ReviewError(409, "conflict")
                content = row["content"]
                if not isinstance(content, str):
                    raise ReviewError(409, "conflict")
                if (candidate_review.statement_sha256(content)
                        != flat["statement_sha256"]
                        or content_hash(content) != flat["content_hash"]):
                    raise ReviewError(409, "conflict")
                if (flat["source_turn_id"] != row["source_turn_id"]
                        or flat["metadata"]["source"] != row["source"]
                        or flat["metadata"]["category"] != row["category"]):
                    raise ReviewError(409, "conflict")
                if row["status"] != "pending" or row["memory_id"]:
                    raise ReviewError(409, "conflict")
                proposal_expires = row["expires_at"]
                if proposal_expires is not None and not isinstance(
                        proposal_expires, str):
                    raise ReviewError(409, "conflict")
                try:
                    now = candidate_review._utcnow()
                    preview_expires = candidate_review._parse_utc(
                        flat["expires_at"])
                    if now >= preview_expires:
                        raise ReviewError(409, "conflict")
                    if proposal_expires is not None \
                            and now >= candidate_review._parse_utc(
                                proposal_expires):
                        raise ReviewError(409, "conflict")
                except ReviewError:
                    raise
                except (TypeError, ValueError):
                    raise ReviewError(409, "conflict") from None
                return flat, row

    def preview(self, principal, proposal_id):
        """Preview one pending proposal with exact authority-bound content."""
        _require_principal_shape(principal)
        try:
            for attempt in range(3):
                try:
                    envelope = self._service.dispatch(
                        "candidate_review_preview", {"id": proposal_id},
                        principal=principal)
                except ConflictError:
                    # This operation's core conflict means already terminal.
                    # The reviewer can only learn that via their own receipt.
                    raise ReviewError(404, "not_found") from None
                try:
                    flat, row = self._read_bound_preview(
                        principal, proposal_id, envelope)
                except _PreviewCollision:
                    if attempt < 2:
                        # Millisecond-resolution core preview digests can
                        # collide across reviewers. Ask the real operation
                        # again after the clock advances; never hand out a
                        # preview whose persisted owner is another reviewer.
                        time.sleep(0.002 * (attempt + 1))
                        continue
                    raise ReviewError(409, "conflict") from None
                writer = flat["writer"]
                proposer = writer.get("proposal_agent")
                if not isinstance(proposer, str):
                    proposer = row["agent"]
                proposer_deployment = writer.get("proposal_deployment")
                if not isinstance(proposer_deployment, str):
                    proposer_deployment = row["deployment"]
                return {
                    "proposal_id": proposal_id,
                    "content": row["content"],
                    "source": flat["metadata"]["source"],
                    "source_turn_id": flat["source_turn_id"],
                    "category": flat["metadata"]["category"],
                    "proposer": proposer,
                    "proposer_deployment": proposer_deployment,
                    "project": self.project,
                    "authority_id": self.authority_id,
                    "namespace": self.namespace,
                    "workspace": self.workspace,
                    "revision": flat["revision"],
                    "statement_sha256": flat["statement_sha256"],
                    "expires_at": flat["expires_at"],
                    "proposal_expires_at": row["expires_at"],
                    "review_envelope_sha256": envelope["review_envelope_sha256"],
                }
        except ReviewError:
            raise
        except Exception as exc:
            _raise_mapped(exc)

    # -- decision -------------------------------------------------------
    @staticmethod
    def _validate_decide_preview(preview):
        if not isinstance(preview, dict):
            raise ReviewError(400, "invalid_request")
        required = (
            "proposal_id", "authority_id", "project", "namespace", "workspace",
            "revision", "statement_sha256", "review_envelope_sha256",
        )
        for key in required:
            if key not in preview:
                raise ReviewError(400, "invalid_request")
        for key in ("proposal_id", "revision", "statement_sha256",
                    "review_envelope_sha256"):
            value = preview[key]
            if not isinstance(value, str) or not value.strip():
                raise ReviewError(400, "invalid_request")
        for key in ("authority_id", "project", "namespace", "workspace"):
            if not isinstance(preview[key], str):
                raise ReviewError(400, "invalid_request")
        return preview

    @staticmethod
    def _make_receipt(proposal_id, state, result, event_key):
        if not isinstance(result, dict) or result.get("status") != state:
            raise ReviewError(503, "unavailable")
        event = result.get(event_key)
        if not isinstance(event, dict):
            raise ReviewError(503, "unavailable")
        event_id = event.get("id")
        decided_at = event.get("created_at")
        if not isinstance(event_id, str) or not event_id \
                or not isinstance(decided_at, str) or not decided_at:
            raise ReviewError(503, "unavailable")
        if state == "approved":
            memory_id = result.get("memory_id")
            if not isinstance(memory_id, str) or not memory_id:
                raise ReviewError(503, "unavailable")
        else:
            memory_id = None
        return {
            "proposal_id": proposal_id,
            "state": state,
            "event_id": event_id,
            "memory_id": memory_id,
            "decided_at": decided_at,
        }

    def decide(self, principal, preview: dict, decision: str, request_id: str, *, fresh_only=False):
        """Approve or reject one exact preview through the protected operations."""
        _require_principal_shape(principal)
        try:
            if decision not in ("approve", "reject"):
                raise ReviewError(400, "invalid_request")
            if not isinstance(request_id, str) or not request_id.strip():
                raise ReviewError(400, "invalid_request")
            preview = self._validate_decide_preview(preview)
            if (preview["project"] != self.project
                    or preview["authority_id"] != self.authority_id
                    or preview["namespace"] != self.namespace
                    or preview["workspace"] != self.workspace):
                raise ReviewError(404, "not_found")
            proposal_id = preview["proposal_id"]
            if decision == "approve":
                # Omit source/category so the authority applies the exact
                # server-owned preview metadata, never caller overrides.
                result = self._service.dispatch(
                    "candidate_review_approve",
                    {
                        "id": proposal_id,
                        "confirmed_content_sha256": preview["statement_sha256"],
                        "request_id": request_id,
                        "review_envelope_sha256":
                            preview["review_envelope_sha256"],
                        "expected_revision": preview["revision"],
                    },
                    principal=principal)
                if fresh_only and result.get('replayed') is True:
                    raise ReviewError(409, 'conflict')
                return self._make_receipt(
                    proposal_id, "approved", result, "review_event")
            result = self._service.dispatch(
                "candidate_reject",
                {
                    "id": proposal_id,
                    "request_id": request_id,
                    "review_envelope_sha256": preview["review_envelope_sha256"],
                    "expected_revision": preview["revision"],
                },
                principal=principal)
            if fresh_only and result.get('replayed') is True:
                raise ReviewError(409, 'conflict')
            return self._make_receipt(
                proposal_id, "rejected", result, "rejection_event")
        except ReviewError:
            raise
        except Exception as exc:
            _raise_mapped(exc)

    # -- receipt readback ----------------------------------------------
    def receipt(self, principal, proposal_id):
        """Read the immutable decision receipt for its original reviewer only."""
        _require_principal_shape(principal)
        try:
            if not isinstance(proposal_id, str) or not proposal_id.strip():
                raise ReviewError(404, "not_found")
            with self._store.read_session():
                with self._store.read_connection() as db:
                    # Live grant/credential/scope reauthorization runs first in
                    # this exact read snapshot; a revoked reviewer sees nothing.
                    require_live_protected_capability(
                        db, self._store, principal, "proposal_review")
                    approval = None
                    rejection = None
                    if _table_exists(db, "candidate_review_events"):
                        approval = db.execute(
                            "SELECT id,candidate_id,memory_id,actor_json,created_at "
                            "FROM candidate_review_events WHERE candidate_id=? "
                            "AND namespace=? AND workspace=?",
                            (proposal_id, self.namespace,
                             self.workspace)).fetchone()
                    if _table_exists(db, "candidate_review_rejections"):
                        rejection = db.execute(
                            "SELECT id,candidate_id,reviewer_principal_id,"
                            "actor_json,created_at FROM candidate_review_rejections "
                            "WHERE candidate_id=? AND namespace=? AND workspace=?",
                            (proposal_id, self.namespace,
                             self.workspace)).fetchone()
                    if approval is not None:
                        try:
                            actor = json.loads(approval["actor_json"])
                        except (TypeError, ValueError):
                            raise ReviewError(503, "unavailable") from None
                        if actor == actor_key(principal):
                            event_id = approval["id"]
                            memory_id = approval["memory_id"]
                            decided_at = approval["created_at"]
                            if not isinstance(event_id, str) or not event_id \
                                    or not isinstance(memory_id, str) \
                                    or not memory_id \
                                    or not isinstance(decided_at, str) \
                                    or not decided_at:
                                raise ReviewError(503, "unavailable")
                            return {
                                "proposal_id": proposal_id,
                                "state": "approved",
                                "event_id": event_id,
                                "memory_id": memory_id,
                                "decided_at": decided_at,
                            }
                    if rejection is not None:
                        if (isinstance(rejection["reviewer_principal_id"], str)
                                and rejection["reviewer_principal_id"]
                                == principal.principal_id):
                            event_id = rejection["id"]
                            decided_at = rejection["created_at"]
                            if not isinstance(event_id, str) or not event_id \
                                    or not isinstance(decided_at, str) \
                                    or not decided_at:
                                raise ReviewError(503, "unavailable")
                            return {
                                "proposal_id": proposal_id,
                                "state": "rejected",
                                "event_id": event_id,
                                "memory_id": None,
                                "decided_at": decided_at,
                            }
                    raise ReviewError(404, "not_found")
        except ReviewError:
            raise
        except Exception as exc:
            _raise_mapped(exc)
