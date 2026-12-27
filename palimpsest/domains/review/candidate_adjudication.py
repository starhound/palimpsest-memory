"""Policy-bound adjudication of pending OpenSearch candidates.

Evaluation is read-only and always available. Anything that changes a candidate
requires an explicit ``PersonalPolicy`` naming the human who authorized it and
the one capture owner it covers. Matching is exact and rule-based (normalized
text, the documented first-person preference frame, and fixed negation
templates). Embedding or vector similarity is never consulted, never decides a
duplicate or conflict, and never merges text. Conflicts are reported and held
for a human. Candidates that belong to protected review, or that were captured
by a different owner, are never touched here.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from palimpsest.domains.opensearch.protected_review import (
    _candidate_claim_id,
    _candidate_effect_id,
)
from palimpsest.domains.review.candidate_duplicates import _signature
from palimpsest.opensearch_aggregate import AggregateConflict, AggregateNotFound
from palimpsest.opensearch_candidates import (
    OpenSearchCandidateService,
    promotion_request_id,
)
from palimpsest.vector_identity import unit_vector

VERSION = "candidate-adjudication-v1"
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_NEGATED = re.compile(r"^I (?:do not|don't) (prefer|like|use|want) (.+)$")
_POSITIVE = re.compile(r"^I (prefer|like|use|want) (.+)$")
_NOT_THE_CASE = re.compile(r"^[Ii]t is not the case that (.+)$")


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _digest(value: Any) -> str:
    return _sha(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True))


def _name(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or "\x00" in value:
        raise ValueError(f"invalid {field}")
    return value


@dataclass(frozen=True)
class PersonalPolicy:
    """Explicit authorization to adjudicate one owner's candidates.

    ``approve_unique`` lets the adjudicator approve a candidate that has no
    exact duplicate, no conflict and a verified source turn. ``consolidate_duplicates``
    lets it reject a candidate that exactly repeats an existing memory or an
    earlier candidate. Both default to off; neither is implied by the other.
    """

    authorized_by: str
    personal_owner: str
    approve_unique: bool = False
    consolidate_duplicates: bool = False

    def __post_init__(self):
        _name(self.authorized_by, "authorized_by")
        _name(self.personal_owner, "personal_owner")
        if type(self.approve_unique) is not bool or type(self.consolidate_duplicates) is not bool:
            raise ValueError("policy switches must be booleans")

    @property
    def actor(self) -> str:
        return "personal-adjudicator:" + self.authorized_by

    @property
    def digest(self) -> str:
        return _digest([VERSION, self.authorized_by, self.personal_owner,
                        self.approve_unique, self.consolidate_duplicates])


def _negation_key(content: str):
    """Return ((subject-key), polarity) for the fixed negation templates, else None."""
    text = " ".join(content.split())
    match = _NEGATED.fullmatch(text)
    if match:
        return ("I", match[1], match[2]), False
    match = _POSITIVE.fullmatch(text)
    if match:
        return ("I", match[1], match[2]), True
    match = _NOT_THE_CASE.fullmatch(text)
    if match:
        return ("fact", " ".join(match[1].split())), False
    return None


def _conflicts(left: str, right: str) -> bool:
    a, b = _negation_key(left), _negation_key(right)
    if a and b and a[0] == b[0] and a[1] != b[1]:
        return True
    # A bare statement against its explicit "It is not the case that" negation.
    for positive, negated in ((left, right), (right, left)):
        key = _negation_key(negated)
        if key and key[0][0] == "fact" and " ".join(positive.split()) == key[0][1]:
            return True
    return False


def _created(row: dict[str, Any]):
    return (row["created_at"], row["resource_id"])


def public_provenance(service: Any, row: dict[str, Any]) -> dict[str, Any]:
    """Content-free capture provenance of one candidate aggregate row.

    ``turn_verified`` re-derives the stored source turn's digests; the turn text and
    the candidate text are never returned. ``created_at`` is the queue's own record
    time, used only to order exact repeats.
    """
    payload = row["payload"]
    verified = False
    try:
        turn = service.aggregates.get(payload["turn_aggregate_id"])["payload"]
        verified = (turn.get("content_sha256") == payload.get("source_sha256")
                    and _sha(turn["content"]) == turn["content_sha256"]
                    and payload["confirmation_sha256"] in turn.get("candidate_digests", ()))
    except (AggregateNotFound, KeyError, ValueError, TypeError):
        verified = False
    automatic = payload.get("automatic_consent")
    return {
        "owner_actor": payload.get("owner_actor"), "created_at": row.get("created_at"),
        "automatic_capture": automatic is not None,
        "consent_version": automatic.get("version") if isinstance(automatic, dict) else None,
        "turn_verified": verified,
    }


def match_content(content: str, own_created: Any, peers: Any, memories: Any):
    """Exact, rule-based duplicate and conflict matching; similarity is never consulted.

    ``peers`` are ``(id, content, created_key)`` of other non-rejected candidates and
    ``memories`` are ``(id, content)`` of active authority records. The earliest exact
    repeat is canonical; later candidates defer to it.
    """
    duplicates: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    mine = _signature(content)
    for ident, text, created in peers:
        if mine is not None and _signature(text) == mine:
            duplicates.append({"kind": "candidate", "id": ident, "canonical": created < own_created})
        elif _conflicts(content, text):
            conflicts.append({"kind": "candidate", "id": ident})
    for ident, text in memories:
        if mine is not None and _signature(text) == mine:
            duplicates.append({"kind": "memory", "id": ident, "canonical": True})
        elif _conflicts(content, text):
            conflicts.append({"kind": "memory", "id": ident})
    return duplicates, conflicts


def recommend(provenance_verified: bool, duplicates: list, conflicts: list,
              truncated: bool) -> dict[str, Any]:
    """The single recommendation rule shared by local and remote evaluation."""
    canonical = [d for d in duplicates if d["canonical"]]
    if not provenance_verified:
        return {"recommendation": "provenance_invalid"}
    if truncated:
        return {"recommendation": "scan_incomplete"}
    if conflicts:
        return {"recommendation": "conflict_hold"}
    if canonical:
        kind = "memory" if any(d["kind"] == "memory" for d in canonical) else "candidate"
        return {"recommendation": f"duplicate_of_{kind}",
                "duplicate_of": sorted(canonical, key=lambda d: (d["kind"] != "memory", d["id"]))[0]["id"]}
    return {"recommendation": "unique"}


def vector_receipt(authority: Any, memory_id: str, content: str) -> dict[str, Any]:
    """Prove the committed authority row carries its own vector, from this content."""
    doc = authority._read(memory_id)
    row = doc["_source"] if doc else None
    if (row is None or row.get("state") != "active" or row.get("content") != content
            or row.get("model") != authority.model):
        raise RuntimeError("committed memory does not match the reviewed candidate")
    vector = unit_vector(row.get("vector"), authority.backend.dimension)
    return {"model": row["model"], "dimension": len(vector),
            "vector_sha256": _digest([round(float(v), 10) for v in vector]),
            "content_sha256": _sha(content), "memory_revision": row.get("revision"),
            "computed_at_commit": True}


class CandidateAdjudicator:
    """Evaluate and, only under an explicit policy, commit candidate decisions."""

    def __init__(self, service: OpenSearchCandidateService, authority: Any, *,
                 protected_review: bool = False, scan_limit: int = 200):
        if (authority.namespace, authority.workspace) != (service.aggregates.namespace,
                                                           service.aggregates.workspace):
            raise ValueError("candidate and memory authority scopes must match")
        if type(scan_limit) is not int or not 1 <= scan_limit <= 1000:
            raise ValueError("scan_limit must be 1 through 1000")
        self.service = service
        self.authority = authority
        self.protected_review = bool(protected_review)
        self.scan_limit = scan_limit

    # -- evidence ---------------------------------------------------------------------------
    @staticmethod
    def _adjudication_id(candidate_id: str) -> str:
        return "adjudication-" + _sha(candidate_id)

    def _row(self, candidate_id: str) -> dict[str, Any]:
        row = self.service.aggregates.get(candidate_id)
        payload = row["payload"]
        content = payload.get("content")
        if (not isinstance(content, str) or _sha(content) != payload.get("confirmation_sha256")
                or not isinstance(payload.get("owner_actor"), str)):
            raise ValueError("invalid candidate")
        return row

    def _protected(self, candidate_id: str) -> bool:
        if self.protected_review:
            return True
        aggregates = self.service.aggregates
        for resource in (_candidate_claim_id(candidate_id), _candidate_effect_id(candidate_id)):
            if aggregates._read(resource) is not None:
                return True
        return False

    def _provenance(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = row["payload"]
        return {
            "candidate_id": row["resource_id"], "candidate_revision": row["revision"],
            "content_sha256": payload["confirmation_sha256"], "turn_id": payload.get("turn_id"),
            "source_sha256": payload.get("source_sha256"), "owner_actor": payload["owner_actor"],
            **{k: v for k, v in public_provenance(self.service, row).items()
               if k in ("automatic_capture", "consent_version", "turn_verified")},
        }

    def _peer_candidates(self, own: str):
        scanned, cursor, truncated = [], None, False
        while True:
            page = self.service.list("all", limit=50, after=cursor)
            for item in page["candidates"]:
                if item["id"] != own and item["status"] != "rejected":
                    scanned.append(self._row(item["id"]))
            cursor = page["next_after"]
            if cursor is None:
                break
            if len(scanned) >= self.scan_limit:
                truncated = True
                break
        return scanned, truncated

    def _memories(self):
        rows, offset, truncated = [], 0, False
        while offset is not None:
            if len(rows) >= self.scan_limit:
                truncated = True
                break
            page = self.authority.browse(limit=25, offset=offset)
            rows.extend(page["results"])
            offset = page["next_offset"]
        return rows, truncated

    def evaluate(self, candidate_id: str) -> dict[str, Any]:
        """Read-only report. Never writes and never needs a policy."""
        row = self._row(candidate_id)
        payload = row["payload"]
        content = payload["content"]
        report: dict[str, Any] = {"version": VERSION, "candidate_id": candidate_id,
                                  "provenance": self._provenance(row), "duplicates": [],
                                  "conflicts": [], "similarity_used": False}
        report["protected_review"] = self._protected(candidate_id)
        decided = row["status"] == "reviewed" or payload.get("decision", "pending") != "pending"
        if report["protected_review"] or decided:
            report["recommendation"] = "protected_review" if report["protected_review"] else "already_decided"
            return report
        peers, peers_truncated = self._peer_candidates(candidate_id)
        memories, memories_truncated = self._memories()
        report["duplicates"], report["conflicts"] = match_content(
            content, _created(row),
            [(p["resource_id"], p["payload"]["content"], _created(p)) for p in peers],
            [(m["id"], m["content"]) for m in memories])
        report["scan"] = {"candidates": len(peers), "memories": len(memories),
                          "truncated": peers_truncated or memories_truncated}
        report.update(recommend(report["provenance"]["turn_verified"], report["duplicates"],
                                report["conflicts"], report["scan"]["truncated"]))
        return report

    # -- commit -----------------------------------------------------------------------------
    def _vector_receipt(self, memory_id: str, content: str) -> dict[str, Any]:
        return vector_receipt(self.authority, memory_id, content)

    def _record(self, candidate_id: str):
        try:
            return self.service.aggregates.get(self._adjudication_id(candidate_id))
        except AggregateNotFound:
            return None

    def _target_witness(self, kind: str, ident: str) -> dict[str, Any] | None:
        """Resolve a duplicate target to a current exact revision and content digest."""
        try:
            if kind == "candidate":
                row = self._row(ident)
                payload = row["payload"]
                if row["status"] == "rejected" or payload.get("decision") == "rejected":
                    return None
                return {"kind": kind, "id": ident, "revision": row["revision"],
                        "content_sha256": payload["confirmation_sha256"]}
            if kind == "memory":
                doc = self.authority._read(ident)
                payload = doc.get("_source") if doc else None
                if (not isinstance(payload, dict) or payload.get("state") != "active"
                        or not self.authority._not_expired(payload)):
                    return None
                return {"kind": kind, "id": ident, "revision": payload.get("revision"),
                        "content_sha256": _sha(payload["content"])}
        except (AggregateNotFound, KeyError, ValueError, TypeError):
            return None
        return None

    def adjudicate(self, candidate_id: str, policy: PersonalPolicy | None) -> dict[str, Any]:
        """Decide one candidate under ``policy``; replay-safe after any interruption."""
        if not isinstance(policy, PersonalPolicy):
            raise PermissionError("explicit personal adjudication policy required")
        existing = self._record(candidate_id)
        if existing is not None:
            return self._finish(candidate_id, existing, policy)
        report = self.evaluate(candidate_id)
        row = self._row(candidate_id)
        recommendation = report["recommendation"]
        base = {"status": "held", "candidate_id": candidate_id, "recommendation": recommendation,
                "report": report}
        if report["provenance"]["owner_actor"] != policy.personal_owner:
            return {**base, "reason": "owner_not_covered_by_policy"}
        if recommendation == "unique" and policy.approve_unique:
            action, target, target_witness = "approve", None, None
        elif recommendation in ("duplicate_of_memory", "duplicate_of_candidate") \
                and policy.consolidate_duplicates:
            action, target = "reject_duplicate", report["duplicate_of"]
            target_kind = next(d["kind"] for d in report["duplicates"]
                               if d["id"] == target and d["canonical"])
            target_witness = self._target_witness(target_kind, target)
            if target_witness is None:
                return {**base, "status": "conflict", "reason": "duplicate_target_changed"}
        else:
            return {**base, "reason": "no_authorized_action"}
        try:
            self.service._require_review_allowed(row)
        except PermissionError as exc:
            return {**base, "reason": str(exc)}
        intent = {"candidate_id": candidate_id, "candidate_revision": row["revision"],
                  "content_sha256": row["payload"]["confirmation_sha256"], "action": action,
                  "duplicate_of": target, "duplicate_target": target_witness,
                  "policy_digest": policy.digest,
                  "authorized_by": policy.authorized_by, "policy_version": VERSION,
                  "provenance": report["provenance"], "outcome": None}
        try:
            record = self.service.aggregates.create(
                self._adjudication_id(candidate_id), intent,
                request_id=f"adjudicate:{candidate_id}:{row['revision']}:{policy.digest}")
        except AggregateConflict:
            return {**base, "status": "conflict", "reason": "adjudication_intent_changed"}
        return self._finish(candidate_id, record, policy)

    def _finish(self, candidate_id: str, record: dict[str, Any], policy: PersonalPolicy):
        intent = record["payload"]
        if intent.get("policy_digest") != policy.digest:
            return {"status": "conflict", "candidate_id": candidate_id,
                    "reason": "adjudicated_under_different_policy"}
        if intent["outcome"] is not None:
            return {"status": "adjudicated", "candidate_id": candidate_id, "replayed": True,
                    "adjudication": record}
        if self._protected(candidate_id):
            return {"status": "held", "candidate_id": candidate_id, "reason": "protected_review"}
        try:
            current = self._row(candidate_id)
        except (AggregateNotFound, KeyError, ValueError, TypeError):
            return {"status": "conflict", "candidate_id": candidate_id,
                    "reason": "candidate_changed_after_adjudication_review"}
        current_payload = current["payload"]
        if current_payload.get("confirmation_sha256") != intent["content_sha256"]:
            return {"status": "conflict", "candidate_id": candidate_id,
                    "reason": "candidate_changed_after_adjudication_review"}
        if current["status"] == "pending" and current["revision"] != intent["candidate_revision"]:
            exact_rejection_replay = (
                intent.get("action") == "reject_duplicate"
                and current_payload.get("decision") == "rejected"
                and current_payload.get("rejection_actor") == policy.actor
                and bool(current["audit"])
                and current["audit"][-1].get("request_id") == f"adjudicate-reject:{candidate_id}"
            )
            if not exact_rejection_replay:
                return {"status": "conflict", "candidate_id": candidate_id,
                        "reason": "candidate_changed_after_adjudication_review"}
        if current["status"] not in ("pending", "reviewed"):
            return {"status": "conflict", "candidate_id": candidate_id,
                    "reason": "candidate_changed_after_adjudication_review"}
        confirmation = intent["content_sha256"]
        if intent["action"] == "approve":
            if (current["status"] == "reviewed"
                    and (current_payload.get("decision") != "approved"
                         or current_payload.get("confirmed_sha256") != confirmation)):
                return {"status": "conflict", "candidate_id": candidate_id,
                        "reason": "candidate_changed_after_adjudication_review"}
            try:
                result = self.service.approve_authoritative(
                    candidate_id, confirmation, self.authority, actor=policy.actor,
                    request_id=f"adjudicate-approve:{candidate_id}",
                    expected_revision=intent["candidate_revision"])
            except AggregateConflict:
                return {"status": "conflict", "candidate_id": candidate_id,
                        "reason": "candidate_changed_after_adjudication_review"}
            except PermissionError:
                return {"status": "held", "candidate_id": candidate_id,
                        "reason": "current_consent_or_review_policy_required"}
            expected_id = self.authority.request_ident(promotion_request_id(candidate_id))
            if result["authority_memory_id"] != expected_id:
                raise RuntimeError("authority memory id does not match the promotion request")
            outcome = {"decision": "approved", "authority_memory_id": expected_id,
                       "authority_revision": result["authority_revision"],
                       "vector": self._vector_receipt(expected_id, result["content"])}
        else:
            already_rejected = (
                current_payload.get("decision") == "rejected"
                and current_payload.get("rejection_actor") == policy.actor
                and bool(current["audit"])
                and current["audit"][-1].get("request_id") == f"adjudicate-reject:{candidate_id}"
            )
            witness = intent.get("duplicate_target")
            if (not already_rejected and (not isinstance(witness, dict)
                    or self._target_witness(witness.get("kind"), witness.get("id")) != witness)):
                return {"status": "conflict", "candidate_id": candidate_id,
                        "reason": "duplicate_target_changed_after_review"}
            try:
                self.service.reject(
                    candidate_id, actor=policy.actor,
                    request_id=f"adjudicate-reject:{candidate_id}",
                    expected_revision=intent["candidate_revision"])
            except AggregateConflict:
                return {"status": "conflict", "candidate_id": candidate_id,
                        "reason": "candidate_changed_after_adjudication_review"}
            except PermissionError:
                return {"status": "held", "candidate_id": candidate_id,
                        "reason": "current_consent_or_review_policy_required"}
            outcome = {"decision": "rejected_duplicate", "duplicate_of": intent["duplicate_of"]}
        done = self.service.aggregates.update(
            record["resource_id"], expected_revision=record["revision"],
            changes={"outcome": outcome}, request_id=f"adjudicate-commit:{candidate_id}")
        return {"status": "adjudicated", "candidate_id": candidate_id, "replayed": False,
                "adjudication": done}
