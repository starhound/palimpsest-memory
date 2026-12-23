"""Opt-in protected candidate review for the OpenSearch authority.

Protected review separates proposal submission from review and binds the
reviewer's approval/rejection to one exact server-owned envelope: operation,
namespace/workspace scope, candidate target and revision, content/confirmation
digests and an expiry.  The reviewer capability is re-read from the native
credential registry at preview and immediately before the decision commit.

This module does not authenticate HTTP callers itself; the authority MCP
surface authenticates the native credential and supplies the live grant check.
Legacy (non-protected) candidate review does not use these helpers.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from datetime import datetime, timedelta, timezone

from palimpsest.opensearch_aggregate import (
    AggregateConflict, AggregateEvidenceKeyUnavailable, AggregateNotFound,
    COMMIT_EVIDENCE_VERSION,
)
from palimpsest.opensearch_candidates import (
    PROMOTION_CATEGORY, promotion_request_id, promotion_source,
)

ENVELOPE_VERSION = "opensearch-candidate-review-envelope-v1"
PREVIEW_TTL_SECONDS = 300
PREVIEW_RESOURCE_PREFIX = "review-preview-"
CANDIDATE_CLAIM_VERSION = "opensearch-candidate-decision-claim-v1"
CANDIDATE_CLAIM_PREFIX = "review-claim-"
CANDIDATE_EFFECT_VERSION = "opensearch-candidate-promotion-effect-v1"
CANDIDATE_EFFECT_PREFIX = "review-effect-"
CLOCK_OBSERVATION_TOLERANCE_SECONDS = 0.25
REVIEW_OPERATIONS = frozenset({"candidate_review_approve", "candidate_review_reject"})
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MAX_REQUEST_ID = 256
_CLAIM_PROOF_FIELDS = frozenset({
    "version", "committed_at", "deadline_at", "resource_id",
    "commit_request_id", "claim_payload_sha256", "claim_revision",
    "claim_seq_no", "claim_primary_term", "decision",
    "review_envelope_sha256", "request_id", "request_started_at",
    "evidence_key_id", "attestation",
})
_CLAIM_SEALED_FIELDS = frozenset({
    "decision_committed_at", "commit_boundary_proof",
})
_EFFECT_FIELDS = frozenset({
    "kind", "version", "candidate_id", "decision_claim_id",
    "review_envelope_sha256", "request_id", "promotion_request_id",
    "authority_memory_id", "content_sha256", "source", "category",
    "state", "observed_revision",
})


class ProtectedReviewRefusal(Exception):
    """A scrubbed protected-review refusal carrying a stable public code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)

    def __str__(self) -> str:
        return self.code


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _monotonic() -> float:
    return time.monotonic()


def _validate_clock_observation(started_at, started_mono, ack_at, ack_mono):
    """Reject wall-clock rollback or a step outside the monotonic window."""
    if (not isinstance(started_at, datetime) or started_at.tzinfo is None
            or started_at.utcoffset() is None
            or not isinstance(ack_at, datetime) or ack_at.tzinfo is None
            or ack_at.utcoffset() is None):
        raise ValueError("clock observation requires timezone-aware timestamps")
    if (type(started_mono) not in (int, float) or type(ack_mono) not in (int, float)
            or not math.isfinite(started_mono) or not math.isfinite(ack_mono)):
        raise ValueError("clock observation requires finite monotonic samples")
    monotonic_elapsed = float(ack_mono) - float(started_mono)
    if monotonic_elapsed < 0:
        raise ValueError("monotonic clock rolled back")
    wall_elapsed = (ack_at.astimezone(timezone.utc)
                    - started_at.astimezone(timezone.utc)).total_seconds()
    if wall_elapsed < 0:
        raise ValueError("wall clock rolled back")
    if abs(wall_elapsed - monotonic_elapsed) > CLOCK_OBSERVATION_TOLERANCE_SECONDS:
        raise ValueError("wall clock step detected during commit observation")
    return ack_at.astimezone(timezone.utc)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _parse_utc(value) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("timezone-aware ISO 8601 timestamp required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timezone-aware ISO 8601 timestamp required")
    return parsed.astimezone(timezone.utc)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _digest_object(value) -> str:
    return _sha256_text(_canonical(value))


def normalize_preview_operation(value) -> str:
    if value in ("approve", "candidate_approve", "candidate_review_approve"):
        return "candidate_review_approve"
    if value in ("reject", "candidate_reject", "candidate_review_reject"):
        return "candidate_review_reject"
    raise ProtectedReviewRefusal("invalid_request")


def _require_digest(value, name: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ProtectedReviewRefusal("conflict")
    return value


def _live(live_check, principal, capability: str) -> None:
    cached = tuple(getattr(principal, "capabilities", ()) or ())
    if capability not in cached:
        raise ProtectedReviewRefusal("request_denied")
    if capability == "proposal_review" and "proposal_submit" in cached:
        raise ProtectedReviewRefusal("request_denied")
    try:
        live_check(principal, capability)
    except ProtectedReviewRefusal:
        raise
    except Exception:
        # Authentication, revocation, expiry and registry unavailability all
        # fail closed as a denied protected capability.
        raise ProtectedReviewRefusal("request_denied") from None


def _claim_decision(live_check, claim_decision, principal, decision_sha256: str) -> dict:
    """Serialize a fresh reviewer decision with revocation via the durable gate.

    Production callers pass the native registry claim hook.  A direct caller
    whose ``live_check`` is a bound registry method gets the same hook; a bare
    synthetic live-check function keeps its legacy contract for fixture tests.
    """
    if claim_decision is None:
        registry = getattr(live_check, "__self__", None)
        method = getattr(registry, "claim_protected_review_decision", None)
        if callable(method):
            claim_decision = lambda principal_arg, decision_id: method(
                principal_arg, "proposal_review", decision_id=decision_id)
    if claim_decision is None:
        live_check(principal, "proposal_review")
        return {"epoch": None}
    try:
        claim = claim_decision(principal, decision_sha256)
    except ProtectedReviewRefusal:
        raise
    except Exception:
        raise ProtectedReviewRefusal("request_denied") from None
    if (not isinstance(claim, dict) or claim.get("decision_id") != decision_sha256
            or type(claim.get("epoch")) is not int or claim["epoch"] < 1):
        raise ProtectedReviewRefusal("request_denied")
    return claim


def _candidate_row(candidate_service, candidate_id):
    if not isinstance(candidate_id, str) or not candidate_id.strip() or len(candidate_id) > 256:
        raise ProtectedReviewRefusal("not_found")
    try:
        return candidate_service.aggregates.get(candidate_id)
    except (AggregateNotFound, ValueError, KeyError):
        raise ProtectedReviewRefusal("not_found") from None


def _validate_candidate(row) -> None:
    payload = row.get("payload") if isinstance(row, dict) else None
    if not isinstance(payload, dict):
        raise ProtectedReviewRefusal("conflict")
    content = payload.get("content")
    confirmation = payload.get("confirmation_sha256")
    owner = payload.get("owner_actor")
    staged = payload.get("memory_id")
    turn_id = payload.get("turn_id")
    source_sha = payload.get("source_sha256")
    if (not isinstance(content, str) or not content
            or not isinstance(confirmation, str) or not _SHA256.fullmatch(confirmation)
            or _sha256_text(content) != confirmation
            or not isinstance(owner, str) or not owner
            or not isinstance(staged, str) or not staged
            or not isinstance(turn_id, str) or not turn_id
            or not isinstance(source_sha, str) or not _SHA256.fullmatch(source_sha)):
        raise ProtectedReviewRefusal("conflict")
    automatic = payload.get("automatic_consent")
    if automatic is not None and not isinstance(automatic, dict):
        raise ProtectedReviewRefusal("conflict")


def _authority_memory_id(authority_store, candidate_id: str) -> str:
    if not hasattr(authority_store, "request_ident"):
        raise ProtectedReviewRefusal("request_denied")
    try:
        memory_id = authority_store.request_ident("candidate-promotion:" + candidate_id)
    except Exception:
        raise ProtectedReviewRefusal("request_denied") from None
    if not isinstance(memory_id, str) or not memory_id:
        raise ProtectedReviewRefusal("request_denied")
    return memory_id


def _stable_fields(row) -> dict:
    payload = row["payload"]
    return {
        "turn_aggregate_id": payload.get("turn_aggregate_id"),
        "turn_id": payload.get("turn_id"),
        "source_sha256": payload.get("source_sha256"),
        "content": payload.get("content"),
        "confirmation_sha256": payload.get("confirmation_sha256"),
        "staged_memory_id": payload.get("memory_id"),
        "owner_actor": payload.get("owner_actor"),
        "automatic_consent": payload.get("automatic_consent"),
    }


def _candidate_revision_sha256(row) -> str:
    return _digest_object(_stable_fields(row))


def _envelope(principal, row, authority_store, operation: str, expires_at: str) -> dict:
    namespace = row["namespace"]
    workspace = row["workspace"]
    candidate_id = row["resource_id"]
    payload = row["payload"]
    if payload["owner_actor"] == principal.principal_id:
        raise ProtectedReviewRefusal("request_denied")
    return {
        "version": ENVELOPE_VERSION,
        "operation": operation,
        "namespace": namespace,
        "workspace": workspace,
        "scope": {"namespace": namespace, "workspace": workspace},
        "target": candidate_id,
        "candidate_id": candidate_id,
        "revision": row["revision"],
        "candidate_revision_sha256": _candidate_revision_sha256(row),
        "content_sha256": _sha256_text(payload["content"]),
        "confirmation_sha256": payload["confirmation_sha256"],
        "turn_id": payload["turn_id"],
        "source_sha256": payload["source_sha256"],
        "owner_actor": payload["owner_actor"],
        "memory_id": _authority_memory_id(authority_store, candidate_id),
        "staged_memory_id": payload["memory_id"],
        "authority_expected_revision": 0,
        "source": "candidate-review:" + candidate_id,
        "category": "general",
        "reviewer_principal_id": principal.principal_id,
        "expires_at": expires_at,
    }


def _envelope_digest(envelope: dict) -> str:
    return _digest_object(envelope)


def _preview_resource_id(digest: str) -> str:
    return PREVIEW_RESOURCE_PREFIX + digest


def _validate_preview_payload(payload, digest: str, candidate_id: str) -> dict:
    if not isinstance(payload, dict) or payload.get("kind") != "candidate_review_preview":
        raise ProtectedReviewRefusal("conflict")
    envelope = payload.get("envelope")
    if (not isinstance(envelope, dict)
            or payload.get("envelope_sha256") != digest
            or payload.get("candidate_id") != candidate_id
            or payload.get("reviewer_principal_id") != envelope.get("reviewer_principal_id")
            or envelope.get("candidate_id") != candidate_id
            or _envelope_digest(envelope) != digest):
        raise ProtectedReviewRefusal("conflict")
    if not isinstance(envelope.get("expires_at"), str):
        raise ProtectedReviewRefusal("conflict")
    try:
        _parse_utc(envelope["expires_at"])
    except (TypeError, ValueError):
        raise ProtectedReviewRefusal("conflict") from None
    return envelope


def preview(candidate_service, authority_store, candidate_id: str, operation, principal, live_check) -> dict:
    """Persist and return one immutable reviewer-bound preview envelope."""
    operation = normalize_preview_operation(operation)
    _require_evidence_key(candidate_service.aggregates)
    _live(live_check, principal, "proposal_review")
    row = _candidate_row(candidate_service, candidate_id)
    _validate_candidate(row)
    if row["status"] != "pending" or row["payload"].get("decision", "pending") != "pending":
        raise ProtectedReviewRefusal("conflict")
    now = _utcnow()
    expires_at = _iso_utc(now + timedelta(seconds=PREVIEW_TTL_SECONDS))
    envelope = _envelope(principal, row, authority_store, operation, expires_at)
    digest = _envelope_digest(envelope)
    resource_id = _preview_resource_id(digest)
    doc_payload = {
        "kind": "candidate_review_preview",
        "envelope": envelope,
        "envelope_sha256": digest,
        "reviewer_principal_id": principal.principal_id,
        "candidate_id": candidate_id,
        "operation": operation,
        "expires_at": expires_at,
    }
    try:
        existing = candidate_service.aggregates.get(resource_id)
    except (AggregateNotFound, ValueError, KeyError):
        existing = None
    if existing is None:
        try:
            candidate_service.aggregates.create(resource_id, doc_payload,
                                                  request_id="preview:" + digest)
        except AggregateConflict:
            try:
                existing = candidate_service.aggregates.get(resource_id)
            except (AggregateNotFound, ValueError, KeyError):
                raise ProtectedReviewRefusal("conflict") from None
    if existing is not None:
        stored = _validate_preview_payload(existing["payload"], digest, candidate_id)
        if stored != envelope:
            raise ProtectedReviewRefusal("conflict")
    return {**envelope, "review_envelope_sha256": digest}


def _verify_preview(candidate_service, authority_store, candidate_id, operation, principal,
                    review_envelope_sha256, expected_revision, request_id, live_check):
    digest = _require_digest(review_envelope_sha256, "review_envelope_sha256")
    if type(expected_revision) is not int or expected_revision < 1:
        raise ProtectedReviewRefusal("conflict")
    if (not isinstance(request_id, str) or not request_id.strip()
            or len(request_id) > _MAX_REQUEST_ID or "\x00" in request_id):
        raise ProtectedReviewRefusal("invalid_request")
    _live(live_check, principal, "proposal_review")
    try:
        stored_doc = candidate_service.aggregates.get(_preview_resource_id(digest))
    except (AggregateNotFound, ValueError, KeyError):
        raise ProtectedReviewRefusal("conflict") from None
    preview_envelope = _validate_preview_payload(stored_doc["payload"], digest, candidate_id)
    if (preview_envelope.get("operation") != operation
            or preview_envelope.get("reviewer_principal_id") != principal.principal_id):
        raise ProtectedReviewRefusal("conflict")
    row = _candidate_row(candidate_service, candidate_id)
    _validate_candidate(row)
    current = _envelope(principal, row, authority_store, operation, preview_envelope["expires_at"])
    static_stored = {key: value for key, value in preview_envelope.items() if key != "revision"}
    static_current = {key: value for key, value in current.items() if key != "revision"}
    if static_stored != static_current:
        raise ProtectedReviewRefusal("conflict")
    if preview_envelope["revision"] != expected_revision:
        raise ProtectedReviewRefusal("conflict")
    try:
        expires = _parse_utc(preview_envelope["expires_at"])
    except (TypeError, ValueError):
        raise ProtectedReviewRefusal("conflict") from None
    payload = row["payload"]
    decision = payload.get("decision", "pending")
    audit = row.get("audit") if isinstance(row.get("audit"), list) else []
    last_event = audit[-1] if audit and isinstance(audit[-1], dict) else None
    if row["status"] == "pending" and decision == "pending":
        if row["revision"] != preview_envelope["revision"]:
            raise ProtectedReviewRefusal("conflict")
        mode = "fresh"
    elif (operation == "candidate_review_approve" and row["status"] == "reviewed"
          and decision == "approved"):
        if (payload.get("review_actor") != principal.principal_id
                or payload.get("confirmed_sha256") != preview_envelope["confirmation_sha256"]
                or row["revision"] != preview_envelope["revision"] + 1
                or last_event is None
                or last_event.get("operation") != "review"
                or last_event.get("actor") != principal.principal_id
                or last_event.get("request_id") != request_id
                or last_event.get("revision") != row["revision"]):
            raise ProtectedReviewRefusal("conflict")
        mode = "replay"
    elif (operation == "candidate_review_reject" and row["status"] == "reviewed"
          and decision == "rejected"):
        if (payload.get("rejection_actor") != principal.principal_id
                or row["revision"] != preview_envelope["revision"] + 1
                or last_event is None
                or last_event.get("operation") != "review"
                or last_event.get("actor") != principal.principal_id
                or last_event.get("request_id") != request_id
                or last_event.get("revision") != row["revision"]):
            raise ProtectedReviewRefusal("conflict")
        mode = "replay"
    else:
        raise ProtectedReviewRefusal("conflict")
    # Decision-time re-read: a grant revoked/expired after the first check wins
    # before any staging or candidate CAS below.  Preview expiry for a *new*
    # decision and the durable pre-expiry decision boundary are enforced by the
    # sealed candidate decision claim in approve(); an already sealed decision
    # may complete/recover its exact effect after preview expiry.
    _live(live_check, principal, "proposal_review")
    return row, preview_envelope, mode


def _review_event(row, candidate_id: str, operation: str, principal, request_id: str,
                  digest: str, mode: str) -> dict:
    audit = row.get("audit") if isinstance(row.get("audit"), list) else []
    last = audit[-1] if audit and isinstance(audit[-1], dict) else {}
    event_id = _sha256_text(_canonical([
        row["namespace"], row["workspace"], "opensearch-protected-review-event-v1",
        candidate_id, operation, request_id, digest,
    ]))
    return {
        "id": event_id,
        "candidate_id": candidate_id,
        "operation": operation,
        "revision": row["revision"],
        "actor": principal.principal_id,
        "reviewer_principal_id": principal.principal_id,
        "request_id": request_id,
        "review_envelope_sha256": digest,
        "confirmed_content_sha256": row["payload"].get("confirmed_sha256")
        if operation == "candidate_review_approve" else None,
        "created_at": last.get("created_at"),
        "replayed": mode == "replay",
    }


def _candidate_claim_id(candidate_id: str) -> str:
    return CANDIDATE_CLAIM_PREFIX + candidate_id


def _candidate_effect_id(candidate_id: str) -> str:
    return CANDIDATE_EFFECT_PREFIX + candidate_id


def _candidate_claim_fixed(aggregates, candidate_id: str, preview_envelope: dict,
                           confirmed_content_sha256: str, digest: str, request_id: str,
                           principal, verified_memory_id: str) -> dict:
    return {
        "kind": "candidate_decision_claim",
        "version": CANDIDATE_CLAIM_VERSION,
        "namespace": aggregates.namespace,
        "workspace": aggregates.workspace,
        "candidate_id": candidate_id,
        "candidate_revision": preview_envelope["revision"],
        "candidate_revision_sha256": preview_envelope["candidate_revision_sha256"],
        "operation": "candidate_review_approve",
        "decision": "approved",
        "request_id": request_id,
        "review_envelope_sha256": digest,
        "reviewer_principal_id": principal.principal_id,
        "owner_actor": preview_envelope["owner_actor"],
        "content_sha256": preview_envelope["content_sha256"],
        "confirmation_sha256": confirmed_content_sha256,
        "staged_memory_id": preview_envelope["staged_memory_id"],
        "authority_memory_id": verified_memory_id,
        "source": preview_envelope["source"],
        "category": preview_envelope["category"],
    }


def _require_evidence_key(aggregates) -> None:
    try:
        aggregates.require_commit_evidence_key()
    except AggregateEvidenceKeyUnavailable:
        raise ProtectedReviewRefusal("protected_review_unavailable") from None


def _validate_candidate_claim_row(aggregates, row, claim_meta, fixed: dict,
                                  expires, expires_text: str):
    """Validate one sealed candidate decision claim and return its gate epoch."""
    if (not isinstance(row, dict) or row.get("resource_id") != _candidate_claim_id(fixed["candidate_id"])
            or row.get("status") != "pending" or row.get("revision") != 2
            or not isinstance(claim_meta, dict)
            or type(claim_meta.get("seq_no")) is not int or claim_meta["seq_no"] < 0
            or type(claim_meta.get("primary_term")) is not int or claim_meta["primary_term"] < 1):
        raise ProtectedReviewRefusal("conflict")
    payload = row.get("payload")
    expected_keys = set(fixed) | {"decision_gate_epoch", "preview_expires_at"} | _CLAIM_SEALED_FIELDS
    if (not isinstance(payload, dict) or set(payload) != expected_keys
            or any(payload.get(key) != value for key, value in fixed.items())):
        raise ProtectedReviewRefusal("conflict")
    epoch = payload.get("decision_gate_epoch")
    if epoch is not None and (type(epoch) is not int or epoch < 1):
        raise ProtectedReviewRefusal("conflict")
    base_payload = {key: value for key, value in payload.items()
                    if key not in ("decision_committed_at", "commit_boundary_proof")}
    try:
        preview_expires_at = _parse_utc(payload.get("preview_expires_at"))
    except (TypeError, ValueError):
        raise ProtectedReviewRefusal("conflict") from None
    if payload.get("preview_expires_at") != expires_text or preview_expires_at != expires:
        raise ProtectedReviewRefusal("conflict")
    proof = payload.get("commit_boundary_proof")
    if not isinstance(proof, dict) or set(proof) != _CLAIM_PROOF_FIELDS:
        raise ProtectedReviewRefusal("conflict")
    expected_fields = {
        "version": COMMIT_EVIDENCE_VERSION,
        "deadline_at": expires_text,
        "resource_id": row.get("resource_id"),
        "commit_request_id": "candidate-claim:" + fixed["candidate_id"],
        "claim_payload_sha256": _digest_object(base_payload),
        "claim_revision": 1,
        "decision": fixed["decision"],
        "review_envelope_sha256": fixed["review_envelope_sha256"],
        "request_id": fixed["request_id"],
    }
    if any(proof.get(key) != value for key, value in expected_fields.items()):
        raise ProtectedReviewRefusal("conflict")
    if payload.get("decision_committed_at") != proof.get("committed_at"):
        raise ProtectedReviewRefusal("conflict")
    if (type(proof.get("claim_seq_no")) is not int or proof["claim_seq_no"] < 0
            or type(proof.get("claim_primary_term")) is not int or proof["claim_primary_term"] < 1
            or claim_meta["seq_no"] <= proof["claim_seq_no"]
            or claim_meta["primary_term"] < proof["claim_primary_term"]):
        raise ProtectedReviewRefusal("conflict")
    key_id = proof.get("evidence_key_id")
    if not isinstance(key_id, str) or _SHA256.fullmatch(key_id) is None:
        raise ProtectedReviewRefusal("conflict")
    try:
        current_key_id = aggregates.commit_evidence_key_id()
    except AggregateEvidenceKeyUnavailable:
        raise ProtectedReviewRefusal("protected_review_unavailable") from None
    if not hmac.compare_digest(key_id, current_key_id):
        raise ProtectedReviewRefusal("protected_review_unavailable")
    if not aggregates.verify_commit_evidence_attestation(proof):
        raise ProtectedReviewRefusal("conflict")
    try:
        deadline_at = _parse_utc(proof.get("deadline_at"))
        committed_at = _parse_utc(proof.get("committed_at"))
        started_at = _parse_utc(proof.get("request_started_at"))
        claim_created = _parse_utc(row.get("created_at"))
    except (TypeError, ValueError):
        raise ProtectedReviewRefusal("conflict") from None
    if (deadline_at != preview_expires_at
            or not started_at <= committed_at < preview_expires_at
            or committed_at < claim_created - timedelta(
                seconds=CLOCK_OBSERVATION_TOLERANCE_SECONDS)):
        raise ProtectedReviewRefusal("conflict")
    audit = row.get("audit")
    expected_changes = {
        "decision_committed_at": payload.get("decision_committed_at"),
        "commit_boundary_proof": proof,
    }
    expected_digest = _digest_object(["update", expected_changes, None])
    if (not isinstance(audit, list) or len(audit) != 1 or not isinstance(audit[0], dict)
            or audit[0].get("request_id") != "candidate-claim-proof:" + fixed["candidate_id"]
            or audit[0].get("digest") != expected_digest
            or audit[0].get("operation") != "update"
            or audit[0].get("actor") is not None
            or audit[0].get("revision") != 2):
        raise ProtectedReviewRefusal("conflict")
    return epoch


def _existing_candidate_claim(aggregates, fixed: dict, expires, expires_text: str):
    try:
        row, claim_meta = aggregates.get_versioned(_candidate_claim_id(fixed["candidate_id"]))
    except (AggregateNotFound, ValueError, KeyError):
        return None
    except (RuntimeError, TypeError):
        raise ProtectedReviewRefusal("conflict") from None
    return _validate_candidate_claim_row(aggregates, row, claim_meta, fixed, expires, expires_text)


def _claim_candidate_decision(aggregates, fixed: dict, gate_epoch: int | None,
                              expires, expires_text: str) -> int | None:
    """Create and seal one durable pre-expiry candidate decision.

    The sealed claim is the authority-observed durable winning decision for
    this exact candidate revision/intent/request/reviewer.  The claim's create
    acknowledgement is sampled with the authority wall clock bracketed by
    monotonic readings and must be strictly before ``expires_at``; the proof
    is HMAC-authenticated by the dedicated authority evidence key and bound to
    the claim payload and storage version.  A provisional/unsealed claim,
    equality at the deadline, or a lost acknowledgement authorizes no effect.
    """
    _require_evidence_key(aggregates)
    existing_epoch = _existing_candidate_claim(aggregates, fixed, expires, expires_text)
    if existing_epoch is not None:
        return existing_epoch
    if _utcnow() >= expires:
        raise ProtectedReviewRefusal("conflict")
    resource_id = _candidate_claim_id(fixed["candidate_id"])
    payload = {
        **fixed,
        "decision_gate_epoch": gate_epoch,
        "preview_expires_at": expires_text,
    }
    started_at = _utcnow()
    if started_at >= expires:
        raise ProtectedReviewRefusal("conflict")
    started_mono = _monotonic()
    try:
        row, claim_meta = aggregates.create(
            resource_id, payload,
            request_id="candidate-claim:" + fixed["candidate_id"],
            include_commit_meta=True)
    except AggregateConflict:
        existing_epoch = _existing_candidate_claim(aggregates, fixed, expires, expires_text)
        if existing_epoch is None:
            raise ProtectedReviewRefusal("conflict") from None
        return existing_epoch
    ack_mono = _monotonic()
    ack_at = _utcnow()
    if claim_meta.get("created") is not True:
        existing_epoch = _existing_candidate_claim(aggregates, fixed, expires, expires_text)
        if existing_epoch is None:
            raise ProtectedReviewRefusal("conflict") from None
        return existing_epoch
    try:
        ack_at = _validate_clock_observation(started_at, started_mono, ack_at, ack_mono)
    except (TypeError, ValueError):
        raise ProtectedReviewRefusal("conflict") from None
    if ack_at >= expires:
        raise ProtectedReviewRefusal("conflict")
    try:
        claim_created = _parse_utc(row.get("created_at"))
    except (TypeError, ValueError):
        raise ProtectedReviewRefusal("conflict") from None
    if ack_at < claim_created - timedelta(seconds=CLOCK_OBSERVATION_TOLERANCE_SECONDS):
        raise ProtectedReviewRefusal("conflict")
    proof = {
        "version": COMMIT_EVIDENCE_VERSION,
        "committed_at": _iso_utc(ack_at),
        "deadline_at": expires_text,
        "resource_id": resource_id,
        "commit_request_id": "candidate-claim:" + fixed["candidate_id"],
        "claim_payload_sha256": _digest_object(payload),
        "claim_revision": 1,
        "claim_seq_no": claim_meta["seq_no"],
        "claim_primary_term": claim_meta["primary_term"],
        "decision": fixed["decision"],
        "review_envelope_sha256": fixed["review_envelope_sha256"],
        "request_id": fixed["request_id"],
        "request_started_at": _iso_utc(started_at),
    }
    try:
        proof["evidence_key_id"] = aggregates.commit_evidence_key_id()
        proof["attestation"] = aggregates.attest_commit_evidence(proof)
    except AggregateEvidenceKeyUnavailable:
        raise ProtectedReviewRefusal("protected_review_unavailable") from None
    changes = {
        "decision_committed_at": proof["committed_at"],
        "commit_boundary_proof": proof,
    }
    try:
        aggregates.update(
            resource_id, expected_revision=1, changes=changes,
            request_id="candidate-claim-proof:" + fixed["candidate_id"])
    except AggregateConflict:
        existing_epoch = _existing_candidate_claim(aggregates, fixed, expires, expires_text)
        if existing_epoch is None:
            raise ProtectedReviewRefusal("conflict") from None
        return existing_epoch
    try:
        stored_row, stored_meta = aggregates.get_versioned(resource_id)
    except (AggregateNotFound, ValueError, KeyError, RuntimeError, TypeError):
        raise ProtectedReviewRefusal("conflict") from None
    return _validate_candidate_claim_row(aggregates, stored_row, stored_meta, fixed, expires, expires_text)


def _effect_binding(candidate_id: str, fixed: dict, claim_epoch: int | None,
                    expires_text: str) -> dict:
    return {
        "kind": "candidate_promotion_effect",
        "version": CANDIDATE_EFFECT_VERSION,
        "candidate_id": candidate_id,
        "decision_claim_id": _candidate_claim_id(candidate_id),
        "review_envelope_sha256": fixed["review_envelope_sha256"],
        "request_id": fixed["request_id"],
        "promotion_request_id": promotion_request_id(candidate_id),
        "authority_memory_id": fixed["authority_memory_id"],
        "content_sha256": fixed["confirmation_sha256"],
        "source": fixed["source"],
        "category": fixed["category"],
        "decision_gate_epoch": claim_epoch,
        "preview_expires_at": expires_text,
    }


def _validate_effect_payload(payload, binding: dict) -> dict:
    if (not isinstance(payload, dict) or set(payload) != set(binding) | _EFFECT_FIELDS
            or any(payload.get(key) != value for key, value in binding.items())
            or payload.get("state") not in ("reserved", "dispatched", "applied_observed")
            or payload.get("observed_revision") not in (None, 1)):
        raise ProtectedReviewRefusal("conflict")
    return payload


def _existing_effect(aggregates, candidate_id: str, binding: dict):
    try:
        row = aggregates.get(_candidate_effect_id(candidate_id))
    except AggregateNotFound:
        return None
    except (RuntimeError, ValueError, TypeError, KeyError):
        raise ProtectedReviewRefusal("conflict") from None
    _validate_effect_payload(row.get("payload"), binding)
    return row


def _ensure_effect_reserved(aggregates, candidate_id: str, binding: dict) -> dict:
    row = _existing_effect(aggregates, candidate_id, binding)
    if row is not None:
        return row
    payload = {**binding, "state": "reserved", "observed_revision": None}
    try:
        aggregates.create(
            _candidate_effect_id(candidate_id), payload,
            request_id="candidate-promotion-effect:" + candidate_id)
    except AggregateConflict:
        row = _existing_effect(aggregates, candidate_id, binding)
        if row is None:
            raise ProtectedReviewRefusal("conflict") from None
        return row
    except (RuntimeError, ValueError, TypeError):
        raise ProtectedReviewRefusal("conflict") from None
    row = _existing_effect(aggregates, candidate_id, binding)
    if row is None:
        raise ProtectedReviewRefusal("conflict")
    return row


def _claim_effect_dispatch(aggregates, candidate_id: str, effect_row: dict,
                           binding: dict) -> tuple[dict, bool]:
    """Durably cross the pre-dispatch boundary before any authority mutation.

    Only a ``reserved`` effect record proves the promotion was never
    dispatched.  An atomic CAS moves it to ``dispatched`` before
    ``remember()`` becomes possible; the winner alone may apply.  Once the
    dispatch marker exists, an absent target is ambiguous (never applied vs
    applied then removed) and recovery must fail closed.  A lost/conflicting
    dispatch acknowledgement therefore never authorizes a target write.
    """
    payload = _validate_effect_payload(effect_row.get("payload"), binding)
    if payload.get("state") != "reserved":
        return effect_row, False
    try:
        aggregates.update(
            _candidate_effect_id(candidate_id), expected_revision=effect_row["revision"],
            changes={"state": "dispatched"},
            request_id="candidate-promotion-effect-dispatch:" + candidate_id)
    except AggregateConflict:
        row = _existing_effect(aggregates, candidate_id, binding)
        if row is None:
            raise ProtectedReviewRefusal("conflict") from None
        return row, False
    except (RuntimeError, ValueError, TypeError):
        raise ProtectedReviewRefusal("conflict") from None
    row = _existing_effect(aggregates, candidate_id, binding)
    if row is None or _validate_effect_payload(row.get("payload"), binding).get("state") != "dispatched":
        raise ProtectedReviewRefusal("conflict")
    return row, True


def _mark_effect_applied(aggregates, candidate_id: str, effect_row: dict,
                         binding: dict) -> None:
    if _validate_effect_payload(effect_row.get("payload"), binding).get("state") == "applied_observed":
        return
    try:
        aggregates.update(
            _candidate_effect_id(candidate_id), expected_revision=effect_row["revision"],
            changes={"state": "applied_observed", "observed_revision": 1},
            request_id="candidate-promotion-effect-applied:" + candidate_id)
        return
    except AggregateConflict:
        pass
    except (RuntimeError, ValueError, TypeError):
        raise ProtectedReviewRefusal("conflict") from None
    row = _existing_effect(aggregates, candidate_id, binding)
    if row is None or _validate_effect_payload(row.get("payload"), binding).get("state") != "applied_observed":
        raise ProtectedReviewRefusal("conflict")


def _promotion_target_state(authority_store, request_id: str, content: str,
                            source: str, category: str) -> dict:
    method = getattr(authority_store, "promotion_effect_state", None)
    if not callable(method):
        raise ProtectedReviewRefusal("conflict")
    try:
        state = method(request_id, content=content, source=source, category=category)
    except Exception:
        raise ProtectedReviewRefusal("conflict") from None
    if (not isinstance(state, dict)
            or not isinstance(state.get("state"), str)
            or not isinstance(state.get("confirmed"), bool)):
        raise ProtectedReviewRefusal("conflict")
    return state


def _promotion_target_state_safe(authority_store, request_id: str, content: str,
                                 source: str, category: str) -> dict:
    try:
        return _promotion_target_state(authority_store, request_id, content, source, category)
    except ProtectedReviewRefusal:
        return {"confirmed": False, "state": "unconfirmed", "memory_id": None,
                "revision": None, "status": None}


def _reconcile_candidate_promotion(candidate_service, authority_store, candidate_id: str,
                                   reviewed: dict, confirmed_content_sha256: str,
                                   preview_envelope: dict, fixed: dict, claim_epoch: int | None,
                                   expires_text: str) -> dict:
    """Complete or reconcile one sealed candidate promotion without replaying it.

    Durable provenance lives in the candidate aggregate (the reserved,
    dispatched/applied promotion effect record) and in the authority target
    itself (exact active revision 1, history/tombstone states).  Only a
    ``reserved`` effect with an absent target is provably never-dispatched and
    may be claimed for first application exactly once under the deterministic
    promotion request id.  Crossing the durable pre-dispatch boundary to
    ``dispatched`` is an atomic CAS; from then on a missing target is
    ambiguous (never applied versus applied then removed) and is reported as
    unconfirmed/conflict without any target write.  A previously observed
    effect that is now missing, forgotten, superseded or ambiguous is likewise
    never recreated or overwritten.
    """
    aggregates = candidate_service.aggregates
    content = reviewed.get("content")
    if (not isinstance(content, str) or _sha256_text(content) != confirmed_content_sha256
            or confirmed_content_sha256 != fixed["confirmation_sha256"]):
        raise ProtectedReviewRefusal("conflict")
    promotion_id = promotion_request_id(candidate_id)
    if not hasattr(authority_store, "request_ident"):
        raise ProtectedReviewRefusal("conflict")
    try:
        expected_memory_id = authority_store.request_ident(promotion_id)
    except Exception:
        raise ProtectedReviewRefusal("conflict") from None
    if expected_memory_id != preview_envelope.get("memory_id"):
        raise ProtectedReviewRefusal("conflict")
    source = preview_envelope["source"]
    category = preview_envelope["category"]
    if source != promotion_source(candidate_id) or category != PROMOTION_CATEGORY:
        raise ProtectedReviewRefusal("conflict")
    binding = _effect_binding(candidate_id, fixed, claim_epoch, expires_text)
    effect_row = _ensure_effect_reserved(aggregates, candidate_id, binding)
    state = _promotion_target_state(authority_store, promotion_id, content, source, category)
    target = state.get("state")
    if (target == "active_revision_1" and state.get("confirmed") is True
            and state.get("memory_id") == expected_memory_id):
        _mark_effect_applied(aggregates, candidate_id, effect_row, binding)
        return {
            "authority_memory_id": expected_memory_id,
            "authority_revision": state.get("revision") or 1,
            "authority_status": "active",
            "authority_promoted": True,
            "authority_effect_state": "active_revision_1",
        }
    if target == "absent":
        effect_payload = _validate_effect_payload(effect_row.get("payload"), binding)
        if effect_payload.get("state") == "applied_observed":
            # We previously observed the effect committed; its target is now
            # missing.  Never recreate a forgotten/removed record.
            raise ProtectedReviewRefusal("conflict")
        if effect_payload.get("state") != "reserved":
            # Dispatch crossed the durable boundary; missing target is
            # ambiguous (never applied vs applied then removed).  Fail closed
            # and never dispatch again or recreate it.
            raise ProtectedReviewRefusal("conflict")
        effect_row, dispatched_now = _claim_effect_dispatch(
            aggregates, candidate_id, effect_row, binding)
        if not dispatched_now:
            # A concurrent or earlier recovery owns/owned dispatch.  It may
            # have completed the exact effect; reconcile read-only if so and
            # otherwise fail closed without any target write.
            observed = _promotion_target_state_safe(
                authority_store, promotion_id, content, source, category)
            if (observed.get("state") == "active_revision_1"
                    and observed.get("confirmed") is True
                    and observed.get("memory_id") == expected_memory_id):
                _mark_effect_applied(aggregates, candidate_id, effect_row, binding)
                return {
                    "authority_memory_id": expected_memory_id,
                    "authority_revision": observed.get("revision") or 1,
                    "authority_status": "active",
                    "authority_promoted": True,
                    "authority_effect_state": "active_revision_1",
                }
            raise ProtectedReviewRefusal("conflict")
        try:
            memory = authority_store.remember(
                content, source, category, request_id=promotion_id)
        except Exception:
            observed = _promotion_target_state_safe(
                authority_store, promotion_id, content, source, category)
            if (observed.get("state") == "active_revision_1"
                    and observed.get("confirmed") is True
                    and observed.get("memory_id") == expected_memory_id):
                _mark_effect_applied(aggregates, candidate_id, effect_row, binding)
            raise
        if (not isinstance(memory, dict) or memory.get("content") != content
                or memory.get("status") != "active" or memory.get("id") != expected_memory_id):
            raise ProtectedReviewRefusal("conflict")
        observed = _promotion_target_state(
            authority_store, promotion_id, content, source, category)
        if (observed.get("state") != "active_revision_1"
                or observed.get("confirmed") is not True
                or observed.get("memory_id") != expected_memory_id):
            raise ProtectedReviewRefusal("conflict")
        _mark_effect_applied(aggregates, candidate_id, effect_row, binding)
        return {
            "authority_memory_id": expected_memory_id,
            "authority_revision": 1,
            "authority_status": "active",
            "authority_promoted": True,
            "authority_effect_state": "active_revision_1",
        }
    # Any existing-but-not-exact target (forgotten, superseded, expired,
    # redacted, mismatched or unreadable) must never be overwritten, recreated
    # or reported as a confirmed effect.
    raise ProtectedReviewRefusal("conflict")


def _read_only_effect_state(candidate_service, authority_store, candidate_id: str,
                            row: dict) -> dict:
    """Read-only classification for receipts; never creates/repairs anything."""
    aggregates = candidate_service.aggregates
    payload = row.get("payload")
    content = payload.get("content") if isinstance(payload, dict) else None
    confirmation = payload.get("confirmation_sha256") if isinstance(payload, dict) else None
    promotion_id = promotion_request_id(candidate_id)
    source = promotion_source(candidate_id)
    expected_memory_id = None
    if hasattr(authority_store, "request_ident"):
        try:
            expected_memory_id = authority_store.request_ident(promotion_id)
        except Exception:
            expected_memory_id = None
    provenance = None
    try:
        effect_row = aggregates.get(_candidate_effect_id(candidate_id))
        effect_payload = effect_row.get("payload") if isinstance(effect_row, dict) else None
        if (isinstance(effect_payload, dict) and effect_payload.get("kind") == "candidate_promotion_effect"
                and effect_payload.get("version") == CANDIDATE_EFFECT_VERSION
                and effect_payload.get("candidate_id") == candidate_id
                and effect_payload.get("authority_memory_id") == expected_memory_id
                and effect_payload.get("content_sha256") == confirmation
                and effect_payload.get("source") == source
                and effect_payload.get("category") == PROMOTION_CATEGORY
                and effect_payload.get("state") in ("reserved", "dispatched", "applied_observed")):
            provenance = effect_payload.get("state")
        else:
            provenance = "unconfirmed"
    except AggregateNotFound:
        provenance = None
    except (RuntimeError, ValueError, TypeError, KeyError):
        provenance = "unconfirmed"
    state = {"confirmed": False, "state": "unconfirmed", "memory_id": None,
             "revision": None, "status": None}
    if isinstance(content, str) and isinstance(confirmation, str) and _sha256_text(content) == confirmation:
        state = _promotion_target_state_safe(
            authority_store, promotion_id, content, source, PROMOTION_CATEGORY)
    target_state = state.get("state")
    confirmed = (state.get("confirmed") is True and target_state == "active_revision_1"
                 and isinstance(expected_memory_id, str)
                 and state.get("memory_id") == expected_memory_id)
    if not confirmed:
        if target_state == "absent" and provenance in ("dispatched", "applied_observed"):
            # Dispatch crossed or effect was observed: missing target is
            # ambiguous (never applied vs applied then removed) -> unconfirmed.
            target_state = "unconfirmed"
        elif target_state == "absent" and provenance == "reserved":
            target_state = "reserved_not_applied"
        elif target_state == "absent" and provenance is None:
            target_state = "absent"
        if provenance == "unconfirmed":
            target_state = "unconfirmed"
    return {
        "confirmed": confirmed,
        "state": target_state,
        "memory_id": state.get("memory_id") if confirmed else None,
        "expected_memory_id": expected_memory_id,
        "observed_revision": state.get("revision"),
        "status": state.get("status") if confirmed else (state.get("status") if target_state != "absent" else None),
        "provenance": provenance,
    }


def approve(candidate_service, authority_store, candidate_id: str, confirmed_content_sha256: str,
            review_envelope_sha256: str | None, expected_revision: int | None, request_id: str,
            principal, live_check, claim_decision=None) -> dict:
    """Approve one exact previewed candidate and promote its authority memory once.

    The reviewed candidate decision and the promoted authority memory are
    separate documents.  A sealed candidate decision claim commits the exact
    decision at an authority-observed pre-expiry boundary before any candidate
    or authority mutation; an exact authorized retry/recovery (live reviewer
    grant still required, so revocation ordering is preserved) may finish the
    promotion after preview expiry without creating a new decision.  Recovery
    inspects durable target/provenance state and never recreates or overwrites
    a forgotten, superseded or ambiguous memory.
    """
    digest = _require_digest(review_envelope_sha256, "review_envelope_sha256")
    if not isinstance(confirmed_content_sha256, str) or not _SHA256.fullmatch(confirmed_content_sha256):
        raise ProtectedReviewRefusal("conflict")
    row, preview_envelope, mode = _verify_preview(
        candidate_service, authority_store, candidate_id, "candidate_review_approve", principal,
        digest, expected_revision, request_id, live_check)
    if (confirmed_content_sha256 != preview_envelope["confirmation_sha256"]
            or confirmed_content_sha256 != _sha256_text(row["payload"]["content"])):
        raise ProtectedReviewRefusal("conflict")
    # Re-check the live grant and exact envelope binding before any claim or
    # mutation.  Revocation committed before this point wins.
    _live(live_check, principal, "proposal_review")
    try:
        expires = _parse_utc(preview_envelope["expires_at"])
    except (TypeError, ValueError):
        raise ProtectedReviewRefusal("conflict") from None
    expires_text = preview_envelope["expires_at"]
    aggregates = candidate_service.aggregates
    if not hasattr(authority_store, "request_ident"):
        raise ProtectedReviewRefusal("conflict")
    try:
        expected_memory_id = authority_store.request_ident(promotion_request_id(candidate_id))
    except Exception:
        raise ProtectedReviewRefusal("conflict") from None
    if expected_memory_id != preview_envelope["memory_id"]:
        raise ProtectedReviewRefusal("conflict")
    fixed = _candidate_claim_fixed(
        aggregates, candidate_id, preview_envelope, confirmed_content_sha256,
        digest, request_id, principal, expected_memory_id)
    existing_epoch = _existing_candidate_claim(aggregates, fixed, expires, expires_text)
    new_decision = existing_epoch is None
    if new_decision:
        if mode != "fresh":
            raise ProtectedReviewRefusal("conflict")
        if _utcnow() >= expires:
            raise ProtectedReviewRefusal("conflict")
        _require_evidence_key(aggregates)
        gate_epoch = _claim_decision(live_check, claim_decision, principal, _digest_object([
            "opensearch-protected-review-decision-v1", aggregates.namespace,
            aggregates.workspace, candidate_id, "candidate_review_approve",
            request_id, digest, principal.principal_id, confirmed_content_sha256,
        ]))["epoch"]
        if _utcnow() >= expires:
            raise ProtectedReviewRefusal("conflict")
        claim_epoch = _claim_candidate_decision(
            aggregates, fixed, gate_epoch, expires, expires_text)
    else:
        claim_epoch = existing_epoch
    # The durable pre-expiry decision now owns this exact candidate decision.
    # Complete the candidate transition/staged activation idempotently and then
    # reconcile or apply the single authority promotion effect.
    try:
        reviewed = candidate_service.approve(
            candidate_id, confirmed_content_sha256,
            actor=principal.principal_id, request_id=request_id)
    except AggregateConflict:
        raise ProtectedReviewRefusal("conflict") from None
    except ValueError:
        raise ProtectedReviewRefusal("conflict") from None
    promotion = _reconcile_candidate_promotion(
        candidate_service, authority_store, candidate_id, reviewed,
        confirmed_content_sha256, preview_envelope, fixed, claim_epoch, expires_text)
    result = {**reviewed, **promotion}
    final_row = aggregates.get(candidate_id)
    return {
        **{key: result[key] for key in (
            "id", "status", "revision", "confirmation_sha256",
            "authority_memory_id", "authority_revision", "authority_status",
            "authority_promoted", "authority_effect_state") if key in result},
        "review_envelope_sha256": digest,
        "review_event": _review_event(final_row, candidate_id, "candidate_review_approve",
                                      principal, request_id, digest, mode),
        "decision_gate_epoch": claim_epoch,
        "replayed": mode == "replay" or not new_decision,
    }


def reject(candidate_service, authority_store, candidate_id: str, request_id: str,
           review_envelope_sha256: str | None, expected_revision: int | None, reason,
           principal, live_check, claim_decision=None) -> dict:
    """Reject one exact previewed pending candidate with reviewer attribution."""
    digest = _require_digest(review_envelope_sha256, "review_envelope_sha256")
    if reason is not None:
        if not isinstance(reason, str) or len(reason) > 500:
            raise ProtectedReviewRefusal("invalid_request")
        reason = reason.strip() or None
    row, preview_envelope, mode = _verify_preview(
        candidate_service, authority_store, candidate_id, "candidate_review_reject", principal,
        digest, expected_revision, request_id, live_check)
    if _utcnow() >= _parse_utc(preview_envelope["expires_at"]):
        raise ProtectedReviewRefusal("conflict")
    gate_epoch = None
    if mode == "fresh":
        gate_epoch = _claim_decision(live_check, claim_decision, principal, _digest_object([
            "opensearch-protected-review-decision-v1", candidate_service.aggregates.namespace,
            candidate_service.aggregates.workspace, candidate_id, "candidate_review_reject",
            request_id, digest, principal.principal_id, preview_envelope["confirmation_sha256"],
        ]))["epoch"]
        if _utcnow() >= _parse_utc(preview_envelope["expires_at"]):
            raise ProtectedReviewRefusal("conflict")
        changes = {"decision": "rejected", "rejection_actor": principal.principal_id}
        if reason is not None:
            changes["rejection_reason"] = reason
        try:
            candidate_service.aggregates.review(
                candidate_id, expected_revision=row["revision"], actor=principal.principal_id,
                request_id=request_id, changes=changes)
        except AggregateConflict:
            raise ProtectedReviewRefusal("conflict") from None
    else:
        if row["payload"].get("rejection_reason") != reason:
            raise ProtectedReviewRefusal("conflict")
    final_row = candidate_service.aggregates.get(candidate_id)
    if (final_row["status"] != "reviewed"
            or final_row["payload"].get("decision") != "rejected"
            or final_row["payload"].get("rejection_actor") != principal.principal_id):
        raise ProtectedReviewRefusal("conflict")
    return {
        "id": candidate_id,
        "status": "rejected",
        "revision": final_row["revision"],
        "confirmation_sha256": preview_envelope["confirmation_sha256"],
        "review_envelope_sha256": digest,
        "review_event": _review_event(final_row, candidate_id, "candidate_review_reject",
                                      principal, request_id, digest, mode),
        "decision_gate_epoch": gate_epoch,
        "replayed": mode == "replay",
    }


def decision_receipt(candidate_service, authority_store, candidate_id: str, request_id: str,
                     principal, live_check) -> dict:
    """Read-only, content-free reconciliation of a committed candidate decision.

    Requires the separately granted ``proposal_receipt`` capability.  It never
    re-stages, re-promotes, appends audit or exposes candidate content, and it
    remains readable after the preview envelope expires.
    """
    _live(live_check, principal, "proposal_receipt")
    if principal.workspace != candidate_service.aggregates.workspace:
        raise ProtectedReviewRefusal("request_denied")
    if (not isinstance(candidate_id, str) or not re.fullmatch(r"candidate-[0-9a-f]{64}", candidate_id)
            or not isinstance(request_id, str) or not request_id.strip()
            or len(request_id) > _MAX_REQUEST_ID or "\x00" in request_id):
        raise ProtectedReviewRefusal("not_found")
    try:
        row = candidate_service.aggregates.get(candidate_id)
    except (AggregateNotFound, ValueError, KeyError):
        raise ProtectedReviewRefusal("not_found") from None
    payload = row.get("payload") if isinstance(row, dict) else None
    audit = row.get("audit") if isinstance(row, dict) and isinstance(row.get("audit"), list) else []
    last = audit[-1] if audit and isinstance(audit[-1], dict) else None
    decision = payload.get("decision") if isinstance(payload, dict) else None
    if (row.get("status") != "reviewed" or decision not in ("approved", "rejected")
            or last is None or last.get("operation") != "review"
            or last.get("request_id") != request_id or last.get("revision") != row.get("revision")
            or not isinstance(payload.get("content"), str)
            or _sha256_text(payload["content"]) != payload.get("confirmation_sha256")):
        raise ProtectedReviewRefusal("not_found")
    actor = payload.get("rejection_actor") if decision == "rejected" else payload.get("review_actor")
    if not isinstance(actor, str) or not actor or last.get("actor") != actor:
        raise ProtectedReviewRefusal("not_found")
    memory_id = None
    expected_memory_id = None
    if decision == "approved" and hasattr(authority_store, "request_ident"):
        try:
            expected_memory_id = authority_store.request_ident(
                "candidate-promotion:" + candidate_id)
        except Exception:
            expected_memory_id = None
    authority_effect = {
        "confirmed": False, "state": "unconfirmed", "memory_id": None,
        "expected_memory_id": expected_memory_id, "observed_revision": None,
        "status": None, "provenance": None,
    }
    if decision == "approved":
        authority_effect = _read_only_effect_state(
            candidate_service, authority_store, candidate_id, row)
        if authority_effect.get("confirmed") is True:
            memory_id = authority_effect.get("memory_id")
    return {
        "committed": True, "decision_committed": True, "read_only": True,
        "candidate_id": candidate_id, "request_id": request_id,
        "receipt": {
            "contract_version": "opensearch-candidate-review-receipt-v1",
            "operation": "candidate_review_approve" if decision == "approved" else "candidate_review_reject",
            "candidate_id": candidate_id, "decision": decision, "request_id": request_id,
            "decision_actor": actor, "candidate_revision": row["revision"],
            "content_sha256": payload.get("confirmation_sha256"),
            "memory_id": memory_id,
            "expected_memory_id": expected_memory_id,
            "decided_at": last.get("created_at"),
        },
        "authority_effect": authority_effect,
    }
