"""Explicit add/edit/forget proposal review for the OpenSearch authority.

Protected deployments refuse direct ``memory_remember`` / ``memory_correct`` /
``memory_forget`` mutations.  This module supplies the proposal contract used
by both Hermes write origins: an authenticated proposer submits one exact
add/edit/forget intent, an independently authenticated reviewer previews and
decides that exact envelope, and the operation is applied at most once.

Reviewer revocation is serialized with the durable decision through the
reviewer's own credential document CAS (``claim_decision``): neither a second
read nor a process-local lock is the decision boundary.  Preview expiry blocks
every new decision, while a separately authorized, content-free and read-only
receipt lookup reconciles a committed decision after expiry.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from palimpsest.opensearch_aggregate import (
    AggregateConflict, AggregateEvidenceKeyUnavailable, AggregateNotFound,
    COMMIT_EVIDENCE_VERSION)
from palimpsest.opensearch_protected_review import ProtectedReviewRefusal

PROPOSAL_VERSION = "opensearch-memory-proposal-v1"
ENVELOPE_VERSION = "opensearch-proposal-review-envelope-v1"
RECEIPT_VERSION = "opensearch-proposal-receipt-v1"
REVIEW_EVENT_VERSION = "opensearch-proposal-review-event-v1"
CLAIM_VERSION = "opensearch-proposal-decision-claim-v1"
CONFIRMATION_VERSION = "opensearch-proposal-confirmation-intent-v1"
COMMIT_EVIDENCE_KIND = "memory_proposal_decision_evidence"
CLOCK_OBSERVATION_TOLERANCE_SECONDS = 0.25
PROPOSAL_PREFIX = "proposal-"
PREVIEW_PREFIX = "proposalpreview-"
CLAIM_PREFIX = "proposalclaim-"
EVIDENCE_PREFIX = "proposalclaimevidence-"
EFFECT_PREFIX = "proposaleffect-"
PROPOSAL_EFFECT_VERSION = "opensearch-proposal-effect-v1"
OPERATIONS = ("add", "edit", "forget")
DECISIONS = ("approve", "reject")
PREVIEW_TTL_SECONDS = 300
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PROPOSAL_ID = re.compile(r"proposal-[0-9a-f]{64}\Z")
_MEMORY_ID = re.compile(r"[0-9a-f]{32,64}\Z")
_RECEIPT_FIELDS = frozenset({
    "contract_version", "operation", "proposal_id", "proposal_revision", "decision",
    "request_id", "decision_actor", "review_envelope_sha256", "target",
    "expected_revision", "resulting_revision", "content_sha256", "intent_sha256",
    "decision_gate_epoch", "decided_at",
})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _monotonic() -> float:
    return time.monotonic()


def _validate_clock_observation(started_at, started_mono, ack_at, ack_mono):
    """Reject wall-clock rollback or a step outside the monotonic window.

    The authority's trusted clock gives an upper bound on the storage commit
    time: the durable acknowledgement was received at ``ack_at``, so the
    commit happened no later than ``ack_at``.  A backwards step, or a wall
    advance that cannot be explained by elapsed monotonic time, is not a
    trustworthy observation and fails closed.
    """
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
    value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _parse_utc(value) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("timezone-aware ISO 8601 timestamp required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timezone-aware ISO 8601 timestamp required")
    return parsed.astimezone(timezone.utc)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _sha_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _digest(value) -> str:
    return _sha_text(_canonical(value))


def _authority_digest(*values) -> str:
    """Match OpenSearchAuthority's internal creation digest exactly."""
    return hashlib.sha256(
        json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()


def _claim_id(proposal_id: str) -> str:
    return CLAIM_PREFIX + proposal_id


def _confirmation_details(proposal_id: str, receipt: dict, review_event: dict) -> dict:
    details = {
        "review_envelope_sha256": receipt["review_envelope_sha256"],
        "review_event_id": review_event["id"],
        "proposal_id": proposal_id,
        "proposal_operation_id": receipt["operation"],
        "proposal_decision_id": receipt["decision"],
        "proposal_target_id": receipt["target"],
        "decision_gate_epoch_count": receipt["decision_gate_epoch"],
    }
    if receipt["operation"] in ("add", "edit") and receipt["target"]:
        details["authority_memory_id"] = receipt["target"]
        details["memory_id"] = receipt["target"]
    return details


def confirmation_audit_event(namespace: str, workspace: str, proposal_id: str,
                             receipt: dict, review_event: dict) -> dict:
    """Return the immutable confirmed decision-audit event and intent record.

    The event id is the deterministic immutable decision identity.  The audit
    chain deduplicates atomically on this request id with an exact field check,
    so concurrent recovery workers can append the confirmation at most once.
    """
    if (not isinstance(receipt, dict) or not isinstance(review_event, dict)
            or not isinstance(proposal_id, str) or not _PROPOSAL_ID.fullmatch(proposal_id)):
        raise ProtectedReviewRefusal("conflict")
    event_id = _digest([
        "opensearch-protected-proposal-confirmation-v1",
        namespace, workspace, proposal_id,
        receipt.get("proposal_revision"), receipt.get("decision"),
        receipt.get("request_id"), receipt.get("decision_actor"),
        receipt.get("review_envelope_sha256"), receipt.get("decision_gate_epoch"),
    ])
    return {
        "version": CONFIRMATION_VERSION,
        "event_id": event_id,
        "request_id": receipt["request_id"],
        "proposal_id": proposal_id,
        "proposal_revision": receipt["proposal_revision"],
        "review_envelope_sha256": receipt["review_envelope_sha256"],
        "decision": receipt["decision"],
        "decision_actor": receipt["decision_actor"],
        "decision_gate_epoch": receipt["decision_gate_epoch"],
        "event": {
            "request_id": event_id,
            "principal": receipt["decision_actor"],
            "operation": "proposal_decide",
            "resource": "authority",
            "outcome": "confirmed",
            "details": _confirmation_details(proposal_id, receipt, review_event),
        },
    }


def _text(value, name: str, limit: int) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or "\x00" in value):
        raise ProtectedReviewRefusal("invalid_request")
    return value


def normalize_decision(value) -> str:
    if value in ("approve", "approved", "proposal_approve"):
        return "approve"
    if value in ("reject", "rejected", "proposal_reject"):
        return "reject"
    raise ProtectedReviewRefusal("invalid_request")


def _require_digest(value, name: str = "digest") -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ProtectedReviewRefusal("conflict")
    return value


def _live(live_check, principal, capability: str) -> None:
    cached = tuple(getattr(principal, "capabilities", ()) or ())
    if capability not in cached or any(item != capability for item in cached):
        raise ProtectedReviewRefusal("request_denied")
    try:
        live = live_check(principal, capability)
    except ProtectedReviewRefusal:
        raise
    except Exception:
        raise ProtectedReviewRefusal("request_denied") from None
    if live is not None and tuple(sorted(live)) != (capability,):
        raise ProtectedReviewRefusal("request_denied")


def _scope_matches(aggregates, payload: dict) -> bool:
    return (payload.get("namespace") == aggregates.namespace
            and payload.get("workspace") == aggregates.workspace)


def proposal_id_for(namespace: str, workspace: str, owner_actor: str, request_id: str) -> str:
    return PROPOSAL_PREFIX + _digest([
        namespace, workspace, PROPOSAL_VERSION, owner_actor, request_id,
    ])


def _proposal_sha256(payload: dict) -> str:
    return _digest(payload)


def _validate_payload(payload, namespace: str, workspace: str) -> dict:
    if (not isinstance(payload, dict) or payload.get("kind") != "memory_proposal"
            or payload.get("namespace") != namespace or payload.get("workspace") != workspace):
        raise ProtectedReviewRefusal("conflict")
    operation = payload.get("operation")
    if operation not in OPERATIONS:
        raise ProtectedReviewRefusal("conflict")
    owner = payload.get("owner_actor")
    intent = payload.get("intent")
    if (not isinstance(owner, str) or not owner or len(owner) > 256
            or not isinstance(intent, str) or not intent.strip() or len(intent) > 1000
            or "\x00" in intent):
        raise ProtectedReviewRefusal("conflict")
    content, digest = payload.get("content"), payload.get("content_sha256")
    target, expected = payload.get("target"), payload.get("expected_revision")
    source, category = payload.get("source"), payload.get("category")
    if operation == "add":
        if (target is not None or type(expected) is not int or expected != 0
                or not isinstance(content, str) or not content.strip() or len(content) > 32768
                or not isinstance(digest, str) or _sha_text(content) != digest
                or not isinstance(source, str) or not source.strip() or len(source) > 256
                or not isinstance(category, str) or not category.strip() or len(category) > 32):
            raise ProtectedReviewRefusal("conflict")
    elif operation == "edit":
        if (not isinstance(target, str) or not _MEMORY_ID.fullmatch(target)
                or type(expected) is not int or expected < 1
                or not isinstance(content, str) or not content.strip() or len(content) > 32768
                or not isinstance(digest, str) or _sha_text(content) != digest
                or not isinstance(source, str) or not source.strip() or len(source) > 256
                or category is not None):
            raise ProtectedReviewRefusal("conflict")
    else:
        if (not isinstance(target, str) or not _MEMORY_ID.fullmatch(target)
                or type(expected) is not int or expected < 1
                or content is not None or digest is not None
                or source is not None or category is not None):
            raise ProtectedReviewRefusal("conflict")
    intent_sha = payload.get("intent_sha256")
    if not isinstance(intent_sha, str) or _sha_text(intent) != intent_sha:
        raise ProtectedReviewRefusal("conflict")
    return payload


def _load_proposal(aggregates, proposal_id) -> dict:
    if not isinstance(proposal_id, str) or not _PROPOSAL_ID.fullmatch(proposal_id):
        raise ProtectedReviewRefusal("not_found")
    try:
        row = aggregates.get(proposal_id)
    except (AggregateNotFound, ValueError, KeyError):
        raise ProtectedReviewRefusal("not_found") from None
    payload = row.get("payload") if isinstance(row, dict) else None
    _validate_payload(payload, aggregates.namespace, aggregates.workspace)
    return row


def _view(row: dict, *, include_content: bool) -> dict:
    payload = row["payload"]
    view = {
        "proposal_id": row["resource_id"],
        "kind": "memory_proposal",
        "version": PROPOSAL_VERSION,
        "operation": payload["operation"],
        "target": payload["target"],
        "expected_revision": payload["expected_revision"],
        "source": payload["source"],
        "category": payload["category"],
        "intent": payload["intent"],
        "intent_sha256": payload["intent_sha256"],
        "content_sha256": payload["content_sha256"],
        "owner_actor": payload["owner_actor"],
        "namespace": payload["namespace"],
        "workspace": payload["workspace"],
        "revision": row["revision"],
        "status": row["status"],
        "decision": payload.get("decision", "pending"),
        "proposal_sha256": _proposal_sha256(payload),
    }
    if include_content:
        view["content"] = payload["content"]
    return view


def submit(aggregates, *, operation, intent, request_id, owner_actor,
           target=None, expected_revision=None, content=None, source=None,
           category=None) -> dict:
    """Persist one exact add/edit/forget proposal owned by the authenticated actor."""
    if operation not in OPERATIONS:
        raise ProtectedReviewRefusal("invalid_request")
    _text(intent, "intent", 1000)
    _text(request_id, "request_id", 256)
    _text(owner_actor, "owner_actor", 256)
    if operation == "add":
        if target not in (None, "") or expected_revision not in (None, 0):
            raise ProtectedReviewRefusal("invalid_request")
        target, expected_revision = None, 0
        category = "general" if category is None else category
        _text(content, "content", 32768)
        _text(source, "source", 256)
        _text(category, "category", 32)
        content_sha256 = _sha_text(content)
    elif operation == "edit":
        if not isinstance(target, str) or not _MEMORY_ID.fullmatch(target):
            raise ProtectedReviewRefusal("invalid_request")
        if type(expected_revision) is not int or expected_revision < 1:
            raise ProtectedReviewRefusal("invalid_request")
        if category is not None:
            raise ProtectedReviewRefusal("invalid_request")
        _text(content, "content", 32768)
        _text(source, "source", 256)
        content_sha256 = _sha_text(content)
    else:
        if not isinstance(target, str) or not _MEMORY_ID.fullmatch(target):
            raise ProtectedReviewRefusal("invalid_request")
        if type(expected_revision) is not int or expected_revision < 1:
            raise ProtectedReviewRefusal("invalid_request")
        if any(value is not None for value in (content, source, category)):
            raise ProtectedReviewRefusal("invalid_request")
        content_sha256 = None
    payload = {
        "kind": "memory_proposal",
        "version": PROPOSAL_VERSION,
        "operation": operation,
        "target": target,
        "expected_revision": expected_revision,
        "content": content,
        "content_sha256": content_sha256,
        "source": source,
        "category": category,
        "intent": intent,
        "intent_sha256": _sha_text(intent),
        "owner_actor": owner_actor,
        "namespace": aggregates.namespace,
        "workspace": aggregates.workspace,
    }
    proposal_id = proposal_id_for(aggregates.namespace, aggregates.workspace, owner_actor, request_id)
    try:
        row = aggregates.create(proposal_id, payload,
                                request_id="proposal-submit:" + proposal_id)
    except AggregateConflict:
        raise ProtectedReviewRefusal("conflict") from None
    payload = _validate_payload(row["payload"], aggregates.namespace, aggregates.workspace)
    if payload["owner_actor"] != owner_actor:
        raise ProtectedReviewRefusal("conflict")
    return _view(row, include_content=True)


def inspect(aggregates, proposal_id, *, actor, capability) -> dict:
    """Read one proposal: owner-scoped for proposers, scoped for reviewers."""
    row = _load_proposal(aggregates, proposal_id)
    payload = row["payload"]
    if capability == "proposal_submit":
        if payload["owner_actor"] != actor:
            raise ProtectedReviewRefusal("not_found")
    elif capability != "proposal_review":
        raise ProtectedReviewRefusal("request_denied")
    return _view(row, include_content=True)


def list_proposals(aggregates, *, actor, capability, state="pending", limit=20,
                   after=None) -> dict:
    if state not in ("pending", "approved", "rejected", "all"):
        raise ProtectedReviewRefusal("invalid_request")
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ProtectedReviewRefusal("invalid_request")
    if after is not None and (not isinstance(after, str) or not _PROPOSAL_ID.fullmatch(after)):
        raise ProtectedReviewRefusal("invalid_request")
    repo = aggregates
    filters = [{"term": {field: value}} for field, value in repo.scope.items()]
    filters.append({"prefix": {"resource_id": PROPOSAL_PREFIX}})
    if state == "pending":
        filters.append({"term": {"status": "pending"}})
    elif state in ("approved", "rejected"):
        filters.append({"term": {"status": "reviewed"}})
    query: dict[str, Any] = {
        "size": 51, "track_total_hits": False,
        "query": {"bool": {"filter": filters}}, "sort": [{"resource_id": "asc"}],
        "_source": ["resource_id", "namespace", "workspace"],
    }
    if after is not None:
        query["search_after"] = [after]
    repo.verify()
    result = repo.backend._request("POST", "/_search?allow_partial_search_results=false", query)
    hit_group = result.get("hits") if isinstance(result, dict) else None
    hits = hit_group.get("hits") if isinstance(hit_group, dict) else None
    if not isinstance(hits, list) or len(hits) > 51 or result.get("timed_out") is not False:
        raise ProtectedReviewRefusal("conflict")
    rows = []
    cursor = after
    checked = 0
    for hit in hits[:50]:
        source = hit.get("_source") if isinstance(hit, dict) else None
        ident = source.get("resource_id") if isinstance(source, dict) else None
        if (not isinstance(ident, str) or not _PROPOSAL_ID.fullmatch(ident)
                or (cursor is not None and ident <= cursor)
                or hit.get("_index") != repo.backend.index
                or hit.get("_id") != repo._doc_id(ident)
                or any(source.get(key) != value for key, value in repo.scope.items())):
            raise ProtectedReviewRefusal("conflict")
        row = _load_proposal(aggregates, ident)
        payload = row["payload"]
        checked += 1
        cursor = ident
        decision = payload.get("decision", "pending")
        if capability == "proposal_submit" and payload["owner_actor"] != actor:
            continue
        if state in ("all", decision):
            rows.append({
                "proposal_id": ident, "operation": payload["operation"],
                "target": payload["target"], "expected_revision": payload["expected_revision"],
                "revision": row["revision"], "status": row["status"], "decision": decision,
                "owner_actor": payload["owner_actor"],
                "content_sha256": payload["content_sha256"],
                "intent_sha256": payload["intent_sha256"],
            })
            if len(rows) == limit:
                break
    repo.verify()
    return {"proposals": rows, "next_after": cursor if checked < len(hits) else None}


def _authority_binding(aggregates, authority_store, row, proposal_id):
    payload = row["payload"]
    operation = payload["operation"]
    if operation == "add":
        if not hasattr(authority_store, "request_ident"):
            raise ProtectedReviewRefusal("request_denied")
        try:
            target = authority_store.request_ident("proposal-apply:" + proposal_id)
        except Exception:
            raise ProtectedReviewRefusal("request_denied") from None
        if not isinstance(target, str) or not _MEMORY_ID.fullmatch(target):
            raise ProtectedReviewRefusal("request_denied")
        return target, 0, None
    target = payload["target"]
    try:
        doc = authority_store._read(target)
    except Exception:
        raise ProtectedReviewRefusal("conflict") from None
    if doc is None or not authority_store._current(doc, target):
        raise ProtectedReviewRefusal("conflict")
    current = doc["_source"]
    if current.get("revision") != payload["expected_revision"]:
        raise ProtectedReviewRefusal("conflict")
    content = current.get("content")
    if not isinstance(content, str):
        raise ProtectedReviewRefusal("conflict")
    return target, payload["expected_revision"], _sha_text(content)


def _envelope(aggregates, authority_store, row, decision, principal, expires_at) -> dict:
    payload = row["payload"]
    proposal_id = row["resource_id"]
    if payload["owner_actor"] == principal.principal_id:
        raise ProtectedReviewRefusal("request_denied")
    target, expected_revision, base_sha = _authority_binding(
        aggregates, authority_store, row, proposal_id)
    return {
        "version": ENVELOPE_VERSION,
        "operation": payload["operation"],
        "decision": decision,
        "namespace": aggregates.namespace,
        "workspace": aggregates.workspace,
        "scope": {"namespace": aggregates.namespace, "workspace": aggregates.workspace},
        "proposal_id": proposal_id,
        "proposal_revision": row["revision"],
        "proposal_sha256": _proposal_sha256(payload),
        "target": target,
        "expected_revision": expected_revision,
        "authority_content_sha256": base_sha,
        "content_sha256": payload["content_sha256"],
        "intent_sha256": payload["intent_sha256"],
        "source": payload["source"],
        "category": payload["category"],
        "owner_actor": payload["owner_actor"],
        "reviewer_principal_id": principal.principal_id,
        "expires_at": expires_at,
    }


def _validate_preview_doc(payload, digest, proposal_id, decision=None):
    if (not isinstance(payload, dict) or payload.get("kind") != "proposal_review_preview"
            or payload.get("envelope_sha256") != digest or payload.get("proposal_id") != proposal_id):
        raise ProtectedReviewRefusal("conflict")
    envelope = payload.get("envelope")
    if (not isinstance(envelope, dict) or envelope.get("proposal_id") != proposal_id
            or envelope.get("reviewer_principal_id") != payload.get("reviewer_principal_id")
            or _digest(envelope) != digest
            or envelope.get("decision") != payload.get("decision")
            or (decision is not None and envelope.get("decision") != decision)
            or not isinstance(envelope.get("expires_at"), str)):
        raise ProtectedReviewRefusal("conflict")
    try:
        _parse_utc(envelope["expires_at"])
    except (TypeError, ValueError):
        raise ProtectedReviewRefusal("conflict") from None
    return envelope


def _require_evidence_key(aggregates) -> None:
    try:
        aggregates.require_commit_evidence_key()
    except AggregateEvidenceKeyUnavailable:
        raise ProtectedReviewRefusal("protected_review_unavailable") from None


def preview(aggregates, authority_store, proposal_id, decision, principal, live_check) -> dict:
    """Persist one immutable reviewer-bound preview envelope for a proposal."""
    decision = normalize_decision(decision)
    _live(live_check, principal, "proposal_review")
    _require_evidence_key(aggregates)
    row = _load_proposal(aggregates, proposal_id)
    if row["status"] != "pending" or row["payload"].get("decision", "pending") != "pending":
        raise ProtectedReviewRefusal("conflict")
    expires_at = _iso_utc(_utcnow() + timedelta(seconds=PREVIEW_TTL_SECONDS))
    envelope = _envelope(aggregates, authority_store, row, decision, principal, expires_at)
    digest = _digest(envelope)
    resource_id = PREVIEW_PREFIX + digest
    doc_payload = {
        "kind": "proposal_review_preview",
        "envelope": envelope,
        "envelope_sha256": digest,
        "reviewer_principal_id": principal.principal_id,
        "proposal_id": proposal_id,
        "decision": decision,
        "expires_at": expires_at,
    }
    try:
        existing = aggregates.get(resource_id)
    except (AggregateNotFound, ValueError, KeyError):
        existing = None
    if existing is None:
        try:
            aggregates.create(resource_id, doc_payload,
                              request_id="proposal-preview:" + digest)
        except AggregateConflict:
            try:
                existing = aggregates.get(resource_id)
            except (AggregateNotFound, ValueError, KeyError):
                raise ProtectedReviewRefusal("conflict") from None
    if existing is not None:
        stored = _validate_preview_doc(existing["payload"], digest, proposal_id, decision)
        if stored != envelope:
            raise ProtectedReviewRefusal("conflict")
    return {**envelope, "review_envelope_sha256": digest}


def _operation_request_id(proposal_id: str) -> str:
    return "proposal-apply:" + proposal_id


def _apply_authority_operation(authority_store, payload: dict, target: str, proposal_id: str, actor: str) -> int:
    operation = payload["operation"]
    request_id = _operation_request_id(proposal_id)
    try:
        if operation == "add":
            result = authority_store.remember(
                payload["content"], payload["source"], payload["category"],
                request_id=request_id)
            if (not isinstance(result, dict) or result.get("id") != target
                    or result.get("content") != payload["content"]
                    or result.get("status") != "active" or result.get("revision") != 1):
                raise ProtectedReviewRefusal("conflict")
            return 1
        if operation == "edit":
            result = authority_store.correct(
                target, payload["content"], payload["source"],
                payload["expected_revision"], actor=actor, request_id=request_id)
            if (not isinstance(result, dict) or result.get("id") != target
                    or result.get("content") != payload["content"]
                    or result.get("status") != "active"
                    or result.get("revision") != payload["expected_revision"] + 1):
                raise ProtectedReviewRefusal("conflict")
            return result["revision"]
        result = authority_store.forget(
            target, payload["expected_revision"], request_id=request_id, actor=actor)
        if (not isinstance(result, dict) or result.get("id") != target
                or result.get("status") != "deleted"
                or result.get("revision") != payload["expected_revision"] + 1
                or not isinstance(result.get("receipt"), dict)):
            raise ProtectedReviewRefusal("conflict")
        return result["revision"]
    except ProtectedReviewRefusal:
        raise
    except Exception:
        raise ProtectedReviewRefusal("conflict") from None


_EFFECT_FIELDS = frozenset({"state", "observed_revision"})


def _effect_id(proposal_id: str) -> str:
    return EFFECT_PREFIX + proposal_id


def _effect_binding(aggregates, proposal_id: str, fixed: dict, claim_epoch: int,
                    expires_text: str) -> dict:
    return {
        "kind": "proposal_apply_effect",
        "version": PROPOSAL_EFFECT_VERSION,
        "namespace": aggregates.namespace,
        "workspace": aggregates.workspace,
        "proposal_id": proposal_id,
        "proposal_revision": fixed["proposal_revision"],
        "proposal_sha256": fixed["proposal_sha256"],
        "operation": fixed["operation"],
        "decision": fixed["decision"],
        "request_id": fixed["request_id"],
        "review_envelope_sha256": fixed["review_envelope_sha256"],
        "reviewer_principal_id": fixed["reviewer_principal_id"],
        "target": fixed["target"],
        "expected_revision": fixed["expected_revision"],
        "authority_content_sha256": fixed["authority_content_sha256"],
        "content_sha256": fixed["content_sha256"],
        "intent_sha256": fixed["intent_sha256"],
        "decision_gate_epoch": claim_epoch,
        "preview_expires_at": expires_text,
    }


def _validate_effect_payload(payload, binding: dict) -> dict:
    if (not isinstance(payload, dict) or set(payload) != set(binding) | _EFFECT_FIELDS
            or any(payload.get(key) != value for key, value in binding.items())
            or payload.get("state") not in ("reserved", "dispatched", "applied_observed")):
        raise ProtectedReviewRefusal("conflict")
    observed = payload.get("observed_revision")
    if payload.get("state") == "applied_observed":
        if observed != binding["expected_revision"] + 1:
            raise ProtectedReviewRefusal("conflict")
    elif observed is not None:
        raise ProtectedReviewRefusal("conflict")
    return payload


def _existing_effect(aggregates, proposal_id: str, binding: dict):
    try:
        row = aggregates.get(_effect_id(proposal_id))
    except AggregateNotFound:
        return None
    except (RuntimeError, ValueError, TypeError, KeyError):
        raise ProtectedReviewRefusal("conflict") from None
    _validate_effect_payload(row.get("payload"), binding)
    return row


def _ensure_effect_reserved(aggregates, proposal_id: str, binding: dict) -> dict:
    row = _existing_effect(aggregates, proposal_id, binding)
    if row is not None:
        return row
    payload = {**binding, "state": "reserved", "observed_revision": None}
    try:
        aggregates.create(
            _effect_id(proposal_id), payload,
            request_id="proposal-effect:" + proposal_id)
    except AggregateConflict:
        row = _existing_effect(aggregates, proposal_id, binding)
        if row is None:
            raise ProtectedReviewRefusal("conflict") from None
        return row
    except (RuntimeError, ValueError, TypeError):
        raise ProtectedReviewRefusal("conflict") from None
    row = _existing_effect(aggregates, proposal_id, binding)
    if row is None:
        raise ProtectedReviewRefusal("conflict")
    return row


def _claim_effect_dispatch(aggregates, proposal_id: str, effect_row: dict,
                           binding: dict) -> tuple[dict, bool]:
    """Durably cross the pre-dispatch boundary before any authority mutation.

    Only a ``reserved`` effect record proves this proposal effect was never
    dispatched.  An atomic CAS moves it to ``dispatched`` before any
    remember/correct/forget call becomes possible; the CAS winner alone may
    perform the authority mutation.  Once the boundary is crossed, an absent
    or unapplied target is ambiguous (never applied vs applied then removed or
    changed) and stays unconfirmed with zero new target/bulk writes.
    """
    payload = _validate_effect_payload(effect_row.get("payload"), binding)
    if payload.get("state") != "reserved":
        return effect_row, False
    try:
        aggregates.update(
            _effect_id(proposal_id), expected_revision=effect_row["revision"],
            changes={"state": "dispatched"},
            request_id="proposal-effect-dispatch:" + proposal_id)
    except AggregateConflict:
        row = _existing_effect(aggregates, proposal_id, binding)
        if row is None:
            raise ProtectedReviewRefusal("conflict") from None
        return row, False
    except (RuntimeError, ValueError, TypeError):
        raise ProtectedReviewRefusal("conflict") from None
    row = _existing_effect(aggregates, proposal_id, binding)
    if (row is None
            or _validate_effect_payload(row.get("payload"), binding).get("state") != "dispatched"):
        raise ProtectedReviewRefusal("conflict")
    return row, True


def _mark_effect_applied(aggregates, proposal_id: str, effect_row: dict,
                         binding: dict, observed_revision: int) -> None:
    payload = _validate_effect_payload(effect_row.get("payload"), binding)
    if (payload.get("state") == "applied_observed"
            and payload.get("observed_revision") == observed_revision):
        return
    try:
        aggregates.update(
            _effect_id(proposal_id), expected_revision=effect_row["revision"],
            changes={"state": "applied_observed", "observed_revision": observed_revision},
            request_id="proposal-effect-applied:" + proposal_id)
        return
    except AggregateConflict:
        pass
    except (RuntimeError, ValueError, TypeError):
        raise ProtectedReviewRefusal("conflict") from None
    row = _existing_effect(aggregates, proposal_id, binding)
    if row is None:
        raise ProtectedReviewRefusal("conflict")
    stored = _validate_effect_payload(row.get("payload"), binding)
    if (stored.get("state") != "applied_observed"
            or stored.get("observed_revision") != observed_revision):
        raise ProtectedReviewRefusal("conflict")


def _applied_revision(authority_store, payload: dict, envelope: dict,
                      proposal_id: str, actor: str):
    """Return the exact applied revision, ``None`` if not applied, or refuse.

    Reconciliation is read-only and identity-exact: the authority document must
    match this proposal's deterministic request id, validated operation, target,
    expected/resulting revision, content/source digests and reviewer actor.
    Anything else is a conflict and is never "repaired" by another mutation.
    """
    operation = payload["operation"]
    target = envelope["target"]
    try:
        doc = authority_store._read(target)
    except Exception:
        raise ProtectedReviewRefusal("conflict") from None
    if operation == "add":
        if doc is None:
            return None
        try:
            current = authority_store._current(doc, target)
        except Exception:
            raise ProtectedReviewRefusal("conflict") from None
        if not current:
            raise ProtectedReviewRefusal("conflict")
        row = doc["_source"]
        digest = _authority_digest(payload["content"], payload["source"], payload["category"])
        if (row.get("state") != "active" or row.get("revision") != 1
                or row.get("content") != payload["content"]
                or row.get("source") != payload["source"]
                or row.get("category") != payload["category"]
                or row.get("creation_digest") != digest):
            raise ProtectedReviewRefusal("conflict")
        return 1
    if doc is None:
        raise ProtectedReviewRefusal("conflict")
    row = doc["_source"]
    if operation == "edit":
        try:
            current = authority_store._current(doc, target)
        except Exception:
            raise ProtectedReviewRefusal("conflict") from None
        if not current:
            raise ProtectedReviewRefusal("conflict")
        revision = row.get("revision")
        expected = payload["expected_revision"]
        if revision == expected:
            content = row.get("content")
            if not isinstance(content, str) or _sha_text(content) != envelope.get("authority_content_sha256"):
                raise ProtectedReviewRefusal("conflict")
            return None
        if revision != expected + 1:
            raise ProtectedReviewRefusal("conflict")
        if (row.get("content") != payload["content"]
                or row.get("source") != payload["source"]):
            raise ProtectedReviewRefusal("conflict")
        request_id = _operation_request_id(proposal_id)
        events = row.get("correction_events")
        matches = [event for event in events
                   if isinstance(event, dict) and event.get("request_id") == request_id] if isinstance(events, list) else []
        if len(matches) != 1:
            raise ProtectedReviewRefusal("conflict")
        event = matches[0]
        if (event.get("old_revision") != expected
                or event.get("new_revision") != revision
                or event.get("actor") != actor
                or event.get("old_content_sha256") != envelope.get("authority_content_sha256")
                or event.get("new_content_sha256") != payload["content_sha256"]
                or event.get("source_ref") != payload["source"]):
            raise ProtectedReviewRefusal("conflict")
        return revision
    if row.get("state") == "forgotten":
        request_id = _operation_request_id(proposal_id)
        try:
            replay = authority_store.forget_receipt(
                target, payload["expected_revision"], request_id, actor=actor)
        except Exception:
            raise ProtectedReviewRefusal("conflict") from None
        receipt = replay.get("receipt") if isinstance(replay, dict) else None
        if (not isinstance(replay, dict) or replay.get("id") != target
                or replay.get("status") != "deleted"
                or replay.get("revision") != payload["expected_revision"] + 1
                or replay.get("request_id") != request_id
                or not isinstance(receipt, dict)
                or receipt.get("operation") != "forget"
                or receipt.get("target") != target
                or receipt.get("expected_revision") != payload["expected_revision"]
                or receipt.get("revision") != payload["expected_revision"] + 1
                or receipt.get("actor") != actor):
            raise ProtectedReviewRefusal("conflict")
        return replay["revision"]
    try:
        current = authority_store._current(doc, target)
    except Exception:
        raise ProtectedReviewRefusal("conflict") from None
    if not current or row.get("revision") != payload["expected_revision"]:
        raise ProtectedReviewRefusal("conflict")
    content = row.get("content")
    if not isinstance(content, str) or _sha_text(content) != envelope.get("authority_content_sha256"):
        raise ProtectedReviewRefusal("conflict")
    return None


def _reconcile_or_apply(aggregates, authority_store, payload: dict, envelope: dict,
                        proposal_id: str, actor: str, binding: dict) -> int:
    effect_row = _ensure_effect_reserved(aggregates, proposal_id, binding)
    applied = _applied_revision(authority_store, payload, envelope, proposal_id, actor)
    if applied is not None:
        _mark_effect_applied(aggregates, proposal_id, effect_row, binding, applied)
        return applied
    effect_payload = _validate_effect_payload(effect_row.get("payload"), binding)
    if effect_payload.get("state") == "applied_observed":
        # The exact effect was previously observed applied and is now gone or
        # no longer matches (forgotten, superseded, removed or ambiguous).
        raise ProtectedReviewRefusal("conflict")
    if effect_payload.get("state") != "reserved":
        # Dispatch already crossed the durable pre-dispatch boundary.  With no
        # exact applied target the outcome is ambiguous (never applied versus
        # applied then removed/changed); fail closed and never dispatch again.
        raise ProtectedReviewRefusal("conflict")
    effect_row, dispatched_now = _claim_effect_dispatch(
        aggregates, proposal_id, effect_row, binding)
    if not dispatched_now:
        # A concurrent or earlier recovery won dispatch.  It may have completed
        # the exact effect; reconcile read-only if so, otherwise fail closed
        # without any new target/bulk write.
        applied = _applied_revision(authority_store, payload, envelope, proposal_id, actor)
        if applied is not None:
            _mark_effect_applied(aggregates, proposal_id, effect_row, binding, applied)
            return applied
        raise ProtectedReviewRefusal("conflict")
    try:
        resulting = _apply_authority_operation(
            authority_store, payload, envelope["target"], proposal_id, actor)
    except ProtectedReviewRefusal:
        applied = _applied_revision(authority_store, payload, envelope, proposal_id, actor)
        if applied is not None:
            _mark_effect_applied(aggregates, proposal_id, effect_row, binding, applied)
            return applied
        raise
    applied = _applied_revision(authority_store, payload, envelope, proposal_id, actor)
    if applied is None or applied != resulting:
        raise ProtectedReviewRefusal("conflict")
    _mark_effect_applied(aggregates, proposal_id, effect_row, binding, applied)
    return applied


def _apply_operation(aggregates, authority_store, payload: dict, envelope: dict,
                     proposal_id: str, actor: str, claim_fixed: dict,
                     gate_epoch: int, expires, expires_text: str) -> tuple[int, int]:
    """Establish the durable proposal winner, then reconcile or apply once.

    This is the approval apply boundary: no authority mutation happens before
    the proposal-scoped durable winning decision claim commits.  The expiry
    boundary is checked at that decision commit; a winning decision irrevocably
    committed before ``expires_at`` may finish applying after expiry.  The
    pre-mutation claim also makes a preempted approval (a later rejection or
    another approval won) refuse with ``conflict`` and zero target effects.
    Before any authority mutation can be dispatched, a durable proposal effect
    record atomically crosses ``reserved`` -> ``dispatched``; only a provably
    never-dispatched ``reserved`` effect may first-apply after an interruption.
    """
    claim_gate_epoch = _claim_proposal_decision(
        aggregates, claim_fixed, gate_epoch, expires, expires_text)
    binding = _effect_binding(
        aggregates, proposal_id, claim_fixed, claim_gate_epoch, expires_text)
    resulting_revision = _reconcile_or_apply(
        aggregates, authority_store, payload, envelope, proposal_id, actor, binding)
    return resulting_revision, claim_gate_epoch


def _claim_payload(aggregates, proposal_id: str, envelope: dict, payload: dict,
                   decision: str, request_id: str, digest: str, principal, reason) -> dict:
    return {
        "kind": "memory_proposal_decision_claim",
        "version": CLAIM_VERSION,
        "namespace": aggregates.namespace,
        "workspace": aggregates.workspace,
        "proposal_id": proposal_id,
        "proposal_revision": envelope["proposal_revision"],
        "proposal_sha256": envelope["proposal_sha256"],
        "operation": payload["operation"],
        "decision": decision,
        "request_id": request_id,
        "review_envelope_sha256": digest,
        "reviewer_principal_id": principal.principal_id,
        "target": envelope["target"],
        "expected_revision": envelope["expected_revision"],
        "authority_content_sha256": envelope["authority_content_sha256"],
        "content_sha256": envelope["content_sha256"],
        "intent_sha256": envelope["intent_sha256"],
        "rejection_reason": reason if decision == "reject" else None,
    }


_CLAIM_FIELDS = frozenset({
    "decision_gate_epoch", "preview_expires_at", "decision_committed_at",
    "commit_boundary_proof",
})
_PROOF_FIELDS = frozenset({
    "version", "committed_at", "deadline_at", "resource_id",
    "commit_request_id", "claim_payload_sha256", "claim_revision",
    "claim_seq_no", "claim_primary_term", "decision",
    "review_envelope_sha256", "request_id", "request_started_at",
    "evidence_key_id", "attestation",
})


def _validate_claim_row(aggregates, row, claim_meta, fixed: dict, expires, expires_text: str) -> int:
    if (not isinstance(row, dict) or row.get("resource_id") != _claim_id(fixed["proposal_id"])
            or row.get("status") != "pending" or row.get("revision") != 2
            or not isinstance(claim_meta, dict)
            or type(claim_meta.get("seq_no")) is not int or claim_meta["seq_no"] < 0
            or type(claim_meta.get("primary_term")) is not int or claim_meta["primary_term"] < 1):
        raise ProtectedReviewRefusal("conflict")
    payload = row.get("payload")
    if (not isinstance(payload, dict)
            or set(payload) != set(fixed) | _CLAIM_FIELDS
            or any(payload.get(key) != value for key, value in fixed.items())):
        raise ProtectedReviewRefusal("conflict")
    epoch = payload.get("decision_gate_epoch")
    if type(epoch) is not int or epoch < 1:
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
    if not isinstance(proof, dict) or set(proof) != _PROOF_FIELDS:
        raise ProtectedReviewRefusal("conflict")
    expected_fields = {
        "version": COMMIT_EVIDENCE_VERSION,
        "deadline_at": expires_text,
        "resource_id": row.get("resource_id"),
        "commit_request_id": "proposal-claim:" + fixed["proposal_id"],
        "claim_payload_sha256": _digest(base_payload),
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
        # A well-formed proof sealed under another (lost or rotated) key is
        # not a proven authority observation under the configured key.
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
    # The trusted authority observed the durable acknowledgement strictly
    # before expiry.  That observation is an upper bound on commit time: the
    # irreversible create committed no later than the acknowledgement.  A claim
    # without this bound evidence, a client/send timestamp, or a proof at
    # equality with the deadline is never a winning decision.
    if (deadline_at != preview_expires_at
            or not started_at <= committed_at < preview_expires_at
            or committed_at < claim_created - timedelta(
                seconds=CLOCK_OBSERVATION_TOLERANCE_SECONDS)):
        raise ProtectedReviewRefusal("conflict")
    audit = row.get("audit")
    expected_request_id = "proposal-claim-proof:" + fixed["proposal_id"]
    expected_changes = {
        "decision_committed_at": payload.get("decision_committed_at"),
        "commit_boundary_proof": proof,
    }
    expected_digest = _digest(["update", expected_changes, None])
    if (not isinstance(audit, list) or len(audit) != 1 or not isinstance(audit[0], dict)
            or audit[0].get("request_id") != expected_request_id
            or audit[0].get("digest") != expected_digest
            or audit[0].get("operation") != "update"
            or audit[0].get("actor") is not None
            or audit[0].get("revision") != 2):
        raise ProtectedReviewRefusal("conflict")
    return epoch


def _existing_claim_epoch(aggregates, fixed: dict, expires, expires_text: str):
    try:
        row, claim_meta = aggregates.get_versioned(_claim_id(fixed["proposal_id"]))
    except (AggregateNotFound, ValueError, KeyError):
        return None
    return _validate_claim_row(aggregates, row, claim_meta, fixed, expires, expires_text)


def _claim_proposal_decision(aggregates, fixed: dict, gate_epoch: int,
                             expires, expires_text: str) -> int:
    """Atomically establish one durable winning decision for a proposal.

    The claim is a separate immutable-payload aggregate document keyed by
    proposal id, created with OpenSearch ``_create`` (create-if-absent).
    Competing reviewers or decisions therefore have exactly one durable
    winner, independent of the per-reviewer credential revocation fence.  An
    exact retry of the winner observes the same claim and keeps its original
    gate epoch.

    Expiry is enforced at the authority-observed durable acknowledgement
    boundary.  The authority samples its trusted wall clock and a monotonic
    reference around the atomic create; a durable acknowledgement received
    strictly before ``expires_at`` is an upper bound on the commit time.  Before
    any effect or review commit is permitted, the authority seals the claim
    with an attested evidence update bound to the exact claim payload/version
    and the observation window.  A provisional claim without valid evidence, a
    pre-send or client timestamp, clock rollback/skew, equality at the
    deadline, or a lost/unobserved acknowledgement never authorizes effects.
    A valid persisted sealed claim permits the already committed decision to
    finish/reconcile after expiry exactly once.  A dedicated authority-held
    private evidence key is required; if it is missing or unusable, protected
    review reports unavailable before creating a claim or applying an effect.
    """
    _require_evidence_key(aggregates)
    existing_epoch = _existing_claim_epoch(aggregates, fixed, expires, expires_text)
    if existing_epoch is not None:
        return existing_epoch
    # Fail fast before attempting the commit; this local read is never proof.
    if _utcnow() >= expires:
        raise ProtectedReviewRefusal("conflict")
    resource_id = _claim_id(fixed["proposal_id"])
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
            request_id="proposal-claim:" + fixed["proposal_id"],
            include_commit_meta=True)
    except AggregateConflict:
        existing_epoch = _existing_claim_epoch(aggregates, fixed, expires, expires_text)
        if existing_epoch is None:
            raise ProtectedReviewRefusal("conflict") from None
        return existing_epoch
    ack_mono = _monotonic()
    ack_at = _utcnow()
    if claim_meta.get("created") is not True:
        # A concurrent writer already established this exact claim.  Only its
        # persisted seal (never mere claim presence) can authorize effects.
        existing_epoch = _existing_claim_epoch(aggregates, fixed, expires, expires_text)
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
        "commit_request_id": "proposal-claim:" + fixed["proposal_id"],
        "claim_payload_sha256": _digest(payload),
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
            request_id="proposal-claim-proof:" + fixed["proposal_id"])
    except AggregateConflict:
        existing_epoch = _existing_claim_epoch(aggregates, fixed, expires, expires_text)
        if existing_epoch is None:
            raise ProtectedReviewRefusal("conflict") from None
        return existing_epoch
    try:
        stored_row, stored_meta = aggregates.get_versioned(resource_id)
    except (AggregateNotFound, ValueError, KeyError):
        raise ProtectedReviewRefusal("conflict") from None
    return _validate_claim_row(aggregates, stored_row, stored_meta, fixed, expires, expires_text)


def _static_envelope_matches(aggregates, authority_store, row, envelope, decision, principal) -> bool:
    """Validate immutable proposal/envelope fields without rereading the target.

    Used only when this exact decision already owns the durable proposal claim,
    so a crash after applying edit/forget (target now at expected+1) can still
    reconcile the already-applied effect.  Exact authority state is checked by
    ``_applied_revision`` before any review commit.
    """
    payload = row["payload"]
    try:
        if payload["operation"] == "add":
            if not hasattr(authority_store, "request_ident"):
                return False
            target = authority_store.request_ident("proposal-apply:" + row["resource_id"])
            expected_revision = 0
        else:
            target = payload["target"]
            expected_revision = payload["expected_revision"]
    except Exception:
        return False
    return (
        envelope.get("version") == ENVELOPE_VERSION
        and envelope.get("operation") == payload["operation"]
        and envelope.get("decision") == decision
        and envelope.get("namespace") == aggregates.namespace
        and envelope.get("workspace") == aggregates.workspace
        and envelope.get("scope") == {"namespace": aggregates.namespace,
                                      "workspace": aggregates.workspace}
        and envelope.get("proposal_id") == row["resource_id"]
        and envelope.get("proposal_revision") == row["revision"]
        and envelope.get("proposal_sha256") == _proposal_sha256(payload)
        and envelope.get("target") == target
        and envelope.get("expected_revision") == expected_revision
        and envelope.get("content_sha256") == payload["content_sha256"]
        and envelope.get("intent_sha256") == payload["intent_sha256"]
        and envelope.get("source") == payload["source"]
        and envelope.get("category") == payload["category"]
        and envelope.get("owner_actor") == payload["owner_actor"]
        and envelope.get("reviewer_principal_id") == principal.principal_id
    )


def _review_event(proposal_id, decision, principal, request_id, digest, proposal_revision):
    return {
        "version": REVIEW_EVENT_VERSION,
        "id": _digest([
            "opensearch-proposal-review-event-v1", proposal_id, decision, request_id,
            digest, principal.principal_id,
        ]),
        "proposal_id": proposal_id,
        "decision": decision,
        "actor": principal.principal_id,
        "reviewer_principal_id": principal.principal_id,
        "request_id": request_id,
        "review_envelope_sha256": digest,
        "proposal_revision": proposal_revision,
    }


def _result_from_row(row, receipt, digest, request_id, principal, *, replayed):
    payload = row["payload"]
    decision = "approved" if receipt["decision"] == "approved" else "rejected"
    return {
        "proposal_id": row["resource_id"],
        "operation": payload["operation"],
        "decision": decision,
        "status": decision,
        "target": receipt["target"],
        "memory_id": receipt["target"] if payload["operation"] in ("add", "edit") else None,
        "expected_revision": receipt["expected_revision"],
        "revision": receipt["resulting_revision"],
        "proposal_revision": row["revision"],
        "content_sha256": receipt["content_sha256"],
        "intent_sha256": receipt["intent_sha256"],
        "review_envelope_sha256": digest,
        "operation_receipt": dict(receipt),
        "review_event": _review_event(row["resource_id"], decision, principal, request_id,
                                      digest, row["revision"]),
        "replayed": replayed,
    }


def _validate_receipt_shape(receipt, proposal_id, decision):
    if (not isinstance(receipt, dict) or set(receipt) != _RECEIPT_FIELDS
            or receipt.get("contract_version") != RECEIPT_VERSION
            or receipt.get("proposal_id") != proposal_id
            or receipt.get("decision") not in ("approved", "rejected")
            or receipt.get("operation") not in OPERATIONS
            or type(receipt.get("proposal_revision")) is not int
            or type(receipt.get("expected_revision")) is not int
            or receipt.get("resulting_revision") is not None
            and type(receipt.get("resulting_revision")) is not int
            or type(receipt.get("decision_gate_epoch")) is not int
            or not isinstance(receipt.get("decision_actor"), str)
            or not receipt.get("decision_actor")
            or not isinstance(receipt.get("request_id"), str)
            or not receipt.get("request_id")):
        raise ProtectedReviewRefusal("conflict")
    if receipt["decision"] not in ("approved", "rejected"):
        raise ProtectedReviewRefusal("conflict")
    if decision is not None and (receipt["decision"] == "approved") != (decision == "approve"):
        raise ProtectedReviewRefusal("conflict")
    return receipt


def decide(aggregates, authority_store, proposal_id, decision, review_envelope_sha256,
           expected_proposal_revision, request_id, confirmed_intent_sha256,
           confirmed_content_sha256, reason, principal, live_check, claim_decision) -> dict:
    """Decide one exact proposal; approval applies the operation exactly once."""
    decision = normalize_decision(decision)
    digest = _require_digest(review_envelope_sha256, "review_envelope_sha256")
    if type(expected_proposal_revision) is not int or expected_proposal_revision < 1:
        raise ProtectedReviewRefusal("conflict")
    _text(request_id, "request_id", 256)
    _require_digest(confirmed_intent_sha256, "confirmed_intent_sha256")
    if confirmed_content_sha256 is not None:
        _require_digest(confirmed_content_sha256, "confirmed_content_sha256")
    if reason is not None:
        if not isinstance(reason, str) or len(reason) > 500 or "\x00" in reason:
            raise ProtectedReviewRefusal("invalid_request")
        reason = reason.strip() or None
    if decision == "approve" and reason is not None:
        raise ProtectedReviewRefusal("invalid_request")
    _live(live_check, principal, "proposal_review")
    _require_evidence_key(aggregates)
    try:
        stored_doc = aggregates.get(PREVIEW_PREFIX + digest)
    except (AggregateNotFound, ValueError, KeyError):
        raise ProtectedReviewRefusal("conflict") from None
    envelope = _validate_preview_doc(stored_doc["payload"], digest, proposal_id, decision)
    if envelope.get("reviewer_principal_id") != principal.principal_id:
        raise ProtectedReviewRefusal("conflict")
    row = _load_proposal(aggregates, proposal_id)
    payload = row["payload"]
    expires = _parse_utc(envelope["expires_at"])
    expires_text = envelope["expires_at"]
    now = _utcnow()
    if envelope.get("operation") != payload["operation"]:
        raise ProtectedReviewRefusal("conflict")

    if row["status"] == "reviewed":
        # Preserve the existing gate: an exact decision retry is accepted only
        # before preview expiry; post-expiry reconciliation is receipt-only or
        # authorized confirmation-audit recovery without replaying the decision.
        if now >= expires:
            raise ProtectedReviewRefusal("conflict")
        receipt = _validate_receipt_shape(payload.get("operation_receipt"), proposal_id, decision)
        audit = row.get("audit") if isinstance(row.get("audit"), list) else []
        last = audit[-1] if audit and isinstance(audit[-1], dict) else None
        content_ok = (decision == "reject" and confirmed_content_sha256 is None) or (
            decision == "approve" and receipt.get("content_sha256") == confirmed_content_sha256
            and envelope.get("content_sha256") == confirmed_content_sha256)
        if (receipt.get("request_id") != request_id
                or receipt.get("decision_actor") != principal.principal_id
                or receipt.get("review_envelope_sha256") != digest
                or receipt.get("intent_sha256") != confirmed_intent_sha256
                or not content_ok
                or envelope.get("intent_sha256") != confirmed_intent_sha256
                or row["revision"] != expected_proposal_revision + 1
                or last is None or last.get("operation") != "review"
                or last.get("actor") != principal.principal_id
                or last.get("request_id") != request_id
                or last.get("revision") != row["revision"]):
            raise ProtectedReviewRefusal("conflict")
        if decision == "reject":
            if payload.get("rejection_reason") != reason:
                raise ProtectedReviewRefusal("conflict")
        elif reason is not None:
            raise ProtectedReviewRefusal("conflict")
        return _result_from_row(row, receipt, digest, request_id, principal, replayed=True)

    if row["status"] != "pending" or payload.get("decision", "pending") != "pending":
        raise ProtectedReviewRefusal("conflict")
    if row["revision"] != expected_proposal_revision or envelope.get("proposal_revision") != expected_proposal_revision:
        raise ProtectedReviewRefusal("conflict")
    fixed_claim = _claim_payload(
        aggregates, proposal_id, envelope, payload, decision, request_id, digest,
        principal, reason)
    existing_claim_epoch = _existing_claim_epoch(
        aggregates, fixed_claim, expires, expires_text)
    if existing_claim_epoch is None:
        current = _envelope(aggregates, authority_store, row, decision, principal, expires_text)
        if current != envelope:
            raise ProtectedReviewRefusal("conflict")
    elif not _static_envelope_matches(
            aggregates, authority_store, row, envelope, decision, principal):
        raise ProtectedReviewRefusal("conflict")
    if (decision == "approve" and payload["operation"] in ("add", "edit")
            and confirmed_content_sha256 != envelope.get("content_sha256")):
        raise ProtectedReviewRefusal("conflict")
    if (payload["operation"] == "forget" or decision == "reject") and confirmed_content_sha256 is not None:
        raise ProtectedReviewRefusal("conflict")
    if confirmed_intent_sha256 != envelope.get("intent_sha256"):
        raise ProtectedReviewRefusal("conflict")
    if existing_claim_epoch is None and _utcnow() >= expires:
        raise ProtectedReviewRefusal("conflict")

    decision_sha256 = _digest([
        "opensearch-proposal-decision-v1", aggregates.namespace, aggregates.workspace,
        proposal_id, decision, request_id, digest, principal.principal_id,
        envelope["operation"], envelope["target"], envelope["expected_revision"],
        envelope["content_sha256"], envelope["intent_sha256"],
    ])
    try:
        claim = claim_decision(principal, decision_sha256)
    except ProtectedReviewRefusal:
        raise
    except Exception:
        raise ProtectedReviewRefusal("request_denied") from None
    if (not isinstance(claim, dict) or type(claim.get("epoch")) is not int
            or claim["epoch"] < 1 or claim.get("decision_id") != decision_sha256):
        raise ProtectedReviewRefusal("request_denied")
    # The credential claim is a reservation/revocation fence, not the durable
    # decision.  If this call had no pre-existing winning decision and the
    # clock crossed the deadline while holding that reservation, fail closed
    # before committing any decision or mutation.
    if (_existing_claim_epoch(aggregates, fixed_claim, expires, expires_text) is None
            and _utcnow() >= expires):
        raise ProtectedReviewRefusal("conflict")
    resulting_revision = None
    if decision == "approve":
        resulting_revision, claim_gate_epoch = _apply_operation(
            aggregates, authority_store, payload, envelope, proposal_id,
            principal.principal_id, fixed_claim, claim["epoch"], expires, expires_text)
    else:
        claim_gate_epoch = _claim_proposal_decision(
            aggregates, fixed_claim, claim["epoch"], expires, expires_text)
    decided_at = _iso_utc(_utcnow())
    receipt = {
        "contract_version": RECEIPT_VERSION,
        "operation": payload["operation"],
        "proposal_id": proposal_id,
        "proposal_revision": expected_proposal_revision,
        "decision": "approved" if decision == "approve" else "rejected",
        "request_id": request_id,
        "decision_actor": principal.principal_id,
        "review_envelope_sha256": digest,
        "target": envelope["target"],
        "expected_revision": envelope["expected_revision"],
        "resulting_revision": resulting_revision,
        "content_sha256": envelope["content_sha256"],
        "intent_sha256": envelope["intent_sha256"],
        "decision_gate_epoch": claim_gate_epoch,
        "decided_at": decided_at,
    }
    review_event = _review_event(
        proposal_id, receipt["decision"], principal, request_id, digest,
        expected_proposal_revision + 1)
    confirmation_intent = confirmation_audit_event(
        aggregates.namespace, aggregates.workspace, proposal_id, receipt, review_event)
    changes = {
        "decision": receipt["decision"],
        "review_actor": principal.principal_id,
        "review_envelope_sha256": digest,
        "confirmed_content_sha256": confirmed_content_sha256,
        "confirmed_intent_sha256": confirmed_intent_sha256,
        "operation_receipt": receipt,
        "confirmation_intent": confirmation_intent,
    }
    if decision == "reject":
        changes["rejection_reason"] = reason
        changes["rejection_actor"] = principal.principal_id
    try:
        reviewed = aggregates.review(
            proposal_id, expected_revision=expected_proposal_revision,
            actor=principal.principal_id, request_id=request_id, changes=changes)
    except AggregateConflict:
        latest = _load_proposal(aggregates, proposal_id)
        if latest["status"] != "reviewed":
            raise ProtectedReviewRefusal("conflict") from None
        stored_receipt = _validate_receipt_shape(
            latest["payload"].get("operation_receipt"), proposal_id, decision)
        if (stored_receipt.get("request_id") != request_id
                or stored_receipt.get("decision_actor") != principal.principal_id
                or stored_receipt.get("review_envelope_sha256") != digest):
            raise ProtectedReviewRefusal("conflict") from None
        return _result_from_row(latest, stored_receipt, digest, request_id, principal, replayed=True)
    final_row = _load_proposal(aggregates, proposal_id)
    if (final_row["status"] != "reviewed"
            or final_row["payload"].get("decision") != receipt["decision"]
            or final_row["payload"].get("operation_receipt") != receipt):
        raise ProtectedReviewRefusal("conflict")
    return _result_from_row(final_row, receipt, digest, request_id, principal, replayed=False)


def receipt(aggregates, proposal_id, request_id, principal, live_check) -> dict:
    """Read-only, content-free reconciliation of a committed decision.

    Requires the separately granted ``proposal_receipt`` capability.  Preview
    expiry and revocation of other capabilities do not affect this lookup, and
    it never applies the operation again or reveals content/source/intent text.
    """
    _live(live_check, principal, "proposal_receipt")
    if principal.workspace != aggregates.workspace:
        raise ProtectedReviewRefusal("request_denied")
    _text(request_id, "request_id", 256)
    row = _load_proposal(aggregates, proposal_id)
    payload = row["payload"]
    stored_receipt = payload.get("operation_receipt")
    if (row["status"] != "reviewed" or not isinstance(stored_receipt, dict)
            or stored_receipt.get("contract_version") != RECEIPT_VERSION
            or stored_receipt.get("proposal_id") != proposal_id
            or stored_receipt.get("request_id") != request_id):
        raise ProtectedReviewRefusal("not_found")
    _validate_receipt_shape(stored_receipt, proposal_id, None)
    audit = row.get("audit") if isinstance(row.get("audit"), list) else []
    last = audit[-1] if audit and isinstance(audit[-1], dict) else None
    if (last is None or last.get("operation") != "review"
            or last.get("actor") != stored_receipt["decision_actor"]
            or last.get("request_id") != request_id
            or last.get("revision") != row["revision"]):
        raise ProtectedReviewRefusal("not_found")
    safe = {key: stored_receipt[key] for key in (
        "contract_version", "operation", "proposal_id", "proposal_revision",
        "decision", "request_id", "decision_actor", "review_envelope_sha256",
        "target", "expected_revision", "resulting_revision", "content_sha256",
        "intent_sha256", "decision_gate_epoch", "decided_at",
    )}
    return {"committed": True, "read_only": True, "proposal_id": proposal_id,
            "request_id": request_id, "receipt": safe}


def _confirmation_for_row(aggregates, row, proposal_id, request_id, principal):
    if principal.workspace != aggregates.workspace:
        raise ProtectedReviewRefusal("request_denied")
    payload = row["payload"]
    stored_receipt = payload.get("operation_receipt")
    if (row["status"] != "reviewed" or not isinstance(stored_receipt, dict)
            or stored_receipt.get("contract_version") != RECEIPT_VERSION
            or stored_receipt.get("proposal_id") != proposal_id
            or stored_receipt.get("request_id") != request_id):
        raise ProtectedReviewRefusal("not_found")
    receipt = _validate_receipt_shape(stored_receipt, proposal_id, None)
    if receipt["decision_actor"] != principal.principal_id:
        raise ProtectedReviewRefusal("request_denied")
    audit = row.get("audit") if isinstance(row.get("audit"), list) else []
    last = audit[-1] if audit and isinstance(audit[-1], dict) else None
    if (last is None or last.get("operation") != "review"
            or last.get("actor") != receipt["decision_actor"]
            or last.get("request_id") != request_id
            or last.get("revision") != row["revision"]):
        raise ProtectedReviewRefusal("not_found")
    review_event = _review_event(
        proposal_id, receipt["decision"], principal, request_id,
        receipt["review_envelope_sha256"], row["revision"])
    expected = confirmation_audit_event(
        aggregates.namespace, aggregates.workspace, proposal_id, receipt, review_event)
    if payload.get("confirmation_intent") != expected:
        raise ProtectedReviewRefusal("conflict")
    return receipt, expected


def confirm_audit(aggregates, proposal_id, request_id, principal, live_check,
                  audit_append, audit_read=None, audit_verify=None) -> dict:
    """Authorized, idempotent recovery of the single confirmed decision audit.

    This never re-applies the memory operation, never changes the proposal or
    its receipt, and survives preview expiry.  Authorization is the decision
    actor's live ``proposal_review`` capability plus the exact persisted
    confirmation intent committed with the decision.  The audit chain dedupes
    atomically on the immutable decision identity (the derived event id).
    Success is reported only after reading back the exact confirmed event and
    verifying chain integrity; append errors with a present event (lost reply)
    are recovered, while absent proof fails closed.
    """
    _live(live_check, principal, "proposal_review")
    _text(request_id, "request_id", 256)
    row = _load_proposal(aggregates, proposal_id)
    receipt, confirmation = _confirmation_for_row(
        aggregates, row, proposal_id, request_id, principal)
    event = confirmation["event"]
    if not callable(audit_append) or not callable(audit_read) or not callable(audit_verify):
        raise ProtectedReviewRefusal("conflict")
    append_error = None
    try:
        audit_append(dict(event))
    except Exception as exc:  # a lost reply is resolved by authoritative readback
        append_error = exc
    try:
        events = audit_read()
        if not isinstance(events, list):
            raise ProtectedReviewRefusal("conflict")
        matches = [record for record in events if isinstance(record, dict)
                   and record.get("request_id") == event["request_id"]]
        if len(matches) != 1:
            raise ProtectedReviewRefusal("conflict")
        saved = matches[0]
        for key in ("request_id", "principal", "operation", "resource", "outcome", "details"):
            if saved.get(key) != event[key]:
                raise ProtectedReviewRefusal("conflict")
        report = audit_verify()
        if not isinstance(report, dict) or report.get("valid") is not True:
            raise ProtectedReviewRefusal("conflict")
    except ProtectedReviewRefusal:
        raise
    except Exception:
        raise ProtectedReviewRefusal("conflict") from None
    return {
        "committed": True,
        "confirmed_audit": True,
        "read_only": False,
        "proposal_id": proposal_id,
        "request_id": request_id,
        "decision": receipt["decision"],
        "decision_actor": receipt["decision_actor"],
        "decision_audit_event_id": event["request_id"],
        "audit_sequence": saved.get("sequence"),
        "append_reply_lost": append_error is not None,
    }
