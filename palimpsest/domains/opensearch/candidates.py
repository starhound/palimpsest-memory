"""Capture and review application service over scoped OpenSearch aggregates.

Promotion is deliberately a two-document protocol: memory is created hidden,
then the candidate is reviewed with the confirmation hash, then memory is
activated. Recall checks both documents, so interruption cannot expose an
unconfirmed proposal. ``recover`` completes only reviewed promotions.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any, Literal

from palimpsest.opensearch_aggregate import (
    AggregateConflict,
    AggregateNotFound,
    OpenSearchAggregate,
)

CandidateState = Literal["pending", "approved", "rejected", "all"]
_CANDIDATE_ID = re.compile(r"candidate-[0-9a-f]{64}")
_LIST_SCAN_LIMIT = 100


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


PROMOTION_REQUEST_PREFIX = "candidate-promotion:"
PROMOTION_SOURCE_PREFIX = "candidate-review:"
PROMOTION_CATEGORY = "general"


def promotion_request_id(candidate_id: str) -> str:
    """Deterministic authority request id for one candidate promotion."""
    return PROMOTION_REQUEST_PREFIX + candidate_id


def promotion_source(candidate_id: str) -> str:
    """Deterministic authority source binding for one candidate promotion."""
    return PROMOTION_SOURCE_PREFIX + candidate_id


class OpenSearchCandidateService:
    def __init__(self, aggregates: OpenSearchAggregate):
        self.aggregates = aggregates
        self._capture_observers: list[Callable[[dict[str, Any]], None]] = []

    def add_capture_observer(self, observer: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Register an operator-owned callback for this instance; returns its remover.

        Called only after a capture was admitted (consent checked) and every aggregate
        write succeeded, with ``namespace``, ``workspace``, ``candidate_ids`` and
        ``automatic``. A replay reports again. Observer failures never reach the caller
        and an observer cannot change the capture result or grant anything.
        """
        if not callable(observer):
            raise TypeError("observer must be callable")
        self._capture_observers.append(observer)

        def remove() -> None:
            try:
                self._capture_observers.remove(observer)
            except ValueError:
                pass

        return remove

    def _notify_captured(self, result: dict[str, Any], *, automatic: bool) -> None:
        if not self._capture_observers:
            return
        event = {"namespace": self.aggregates.namespace, "workspace": self.aggregates.workspace,
                 "candidate_ids": tuple(c["id"] for c in result["candidates"]), "automatic": automatic}
        for observer in tuple(self._capture_observers):
            try:
                observer(dict(event))
            except Exception:
                pass

    @staticmethod
    def _consent_id(actor: str, version: int) -> str:
        return "consent-" + hashlib.sha256(actor.encode("utf-8")).hexdigest() + f"-v{version:08d}"

    def _require_capture_allowed(self, actor: str) -> dict[str, Any]:
        policy = self.capture_consent_inspect(actor=actor)
        if policy["state"] == "revoked":
            raise PermissionError("consent_revoked")
        if policy["state"] == "paused":
            raise PermissionError("capture_paused")
        if policy["retention"] == "no_capture":
            raise PermissionError("retention_no_capture")
        # This queue does not classify text into trustworthy categories yet.
        if policy["denied_categories"]:
            raise PermissionError("capture_category_unverified")
        return policy

    def _require_review_allowed(self, candidate: dict[str, Any]) -> None:
        owner = candidate["payload"].get("owner_actor", "anonymous")
        self._require_capture_allowed(owner)

    @staticmethod
    def _consent_default(actor: str, namespace: str, workspace: str) -> dict[str, Any]:
        return {"policy_version": "capture-consent-v1", "version": 0, "explicit": False,
                "namespace": namespace, "workspace": workspace, "actor": actor,
                "source": "legacy-explicit-capture-v1", "state": "active", "denied_categories": [],
                "retention": "durable", "existing_history": "retain", "history_action": "none",
                "recorded_at": None}

    def capture_consent_inspect(self, *, actor: str) -> dict[str, Any]:
        history = self.capture_consent_history(limit=1, actor=actor)["results"]
        return history[0] if history else self._consent_default(
            actor, self.aggregates.namespace, self.aggregates.workspace)

    def capture_consent_history(self, *, actor: str, limit: int = 50) -> dict[str, Any]:
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 200:
            raise ValueError("invalid consent actor")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("consent history limit must be 1 through 500")
        results = []
        # Consent receipts are append-only aggregates. Stop at the first absent
        # version; never infer a grant from a missing receipt.
        # Version 501 is reserved for terminal revocation of a v500 grant.
        for version in range(1, 502):
            try:
                row = self.aggregates.get(self._consent_id(actor, version))
            except AggregateNotFound:
                break
            payload = row["payload"]
            if (payload.get("actor") != actor or type(payload.get("version")) is not int
                    or payload["version"] != version):
                raise RuntimeError("invalid consent receipt binding")
            results.append(payload)
        return {"results": list(reversed(results[-limit:]))}

    def capture_consent_set(self, *, actor: str, state: str, denied_categories: list[str],
                            retention: str, existing_history: str, source: str,
                            expected_version: int) -> dict[str, Any]:
        import re
        from datetime import datetime, timezone
        if state not in ("active", "paused", "revoked"):
            raise ValueError("invalid capture state")
        if retention not in ("durable", "no_capture"):
            raise ValueError("invalid capture retention")
        if existing_history not in ("retain", "separate_erasure"):
            raise ValueError("invalid existing-history policy")
        if (not isinstance(denied_categories, list) or len(denied_categories) > 64
                or any(not isinstance(item, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", item)
                       for item in denied_categories)):
            raise ValueError("invalid denied categories")
        if type(expected_version) is not int or not 0 <= expected_version <= 500:
            raise ValueError("expected_version must be between 0 and 500")
        if expected_version == 500 and state != "revoked":
            raise ValueError("final consent version is reserved for revocation")
        if not isinstance(source, str) or not source.strip() or len(source) > 200 or "\x00" in source:
            raise ValueError("invalid consent source")
        current = self.capture_consent_inspect(actor=actor)
        if current["version"] != expected_version:
            raise AggregateConflict("capture consent version conflict; inspect current policy")
        version = expected_version + 1
        policy = {"policy_version": "capture-consent-v1", "version": version, "explicit": True,
                  "namespace": self.aggregates.namespace, "workspace": self.aggregates.workspace,
                  "actor": actor, "source": source, "state": state,
                  "denied_categories": sorted(set(denied_categories)), "retention": retention,
                  "existing_history": existing_history,
                  "history_action": "none" if existing_history == "retain" else "none_separate_authorization_required",
                  "recorded_at": datetime.now(timezone.utc).isoformat()}
        self.aggregates.create(self._consent_id(actor, version), policy,
                               request_id=f"capture-consent:{actor}:{version}")
        return policy

    def _candidate_id(self, turn_id: str, ordinal: int, content: str) -> str:
        key = json.dumps([turn_id, ordinal, _sha(content)], separators=(",", ":"))
        return "candidate-" + hashlib.sha256(key.encode()).hexdigest()

    @staticmethod
    def _memory_id(candidate_id: str) -> str:
        return "memory-" + hashlib.sha256(candidate_id.encode()).hexdigest()

    def capture(self, turn_id: str, content: str, facts: list[str] | tuple[str, ...], *, request_id: str,
                owner_actor: str = "anonymous") -> dict[str, Any]:
        if isinstance(request_id, str) and request_id.startswith("hermes-turn:"):
            raise PermissionError("Hermes automatic capture requires explicit consent binding")
        return self._capture(turn_id, content, facts, request_id=request_id, owner_actor=owner_actor)

    def capture_automatic(self, turn_id: str, content: str, facts: list[str] | tuple[str, ...], *,
                          request_id: str, owner_actor: str, expected_consent_actor: str,
                          expected_consent_version: int) -> dict[str, Any]:
        if expected_consent_actor != owner_actor:
            raise PermissionError("capture consent actor mismatch")
        if type(expected_consent_version) is not int or not 1 <= expected_consent_version <= 500:
            raise ValueError("invalid expected consent version")
        return self._capture(turn_id, content, facts, request_id=request_id, owner_actor=owner_actor,
                             consent_version=expected_consent_version)

    def _capture(self, turn_id: str, content: str, facts: list[str] | tuple[str, ...], *, request_id: str,
                 owner_actor: str, consent_version: int | None = None) -> dict[str, Any]:
        if not isinstance(owner_actor, str) or not owner_actor.strip() or len(owner_actor) > 200:
            raise ValueError("invalid candidate owner")
        if not isinstance(turn_id, str) or not turn_id.strip() or len(turn_id) > 200:
            raise ValueError("invalid turn_id")
        if not isinstance(content, str) or not content.strip() or len(content) > 32768:
            raise ValueError("invalid source content")
        if not isinstance(facts, (list, tuple)) or not facts or len(facts) > 100:
            raise ValueError("facts must contain 1 to 100 statements")
        if any(not isinstance(f, str) or not f.strip() or len(f) > 32768 for f in facts):
            raise ValueError("each fact must be nonempty bounded text")
        turn_key = "turn-" + hashlib.sha256(turn_id.encode()).hexdigest()
        source = {"turn_id": turn_id, "content": content, "content_sha256": _sha(content),
                  "candidate_digests": [_sha(fact) for fact in facts]}
        binding = {}
        # Admission is a real-time consent read, not a transaction across consent,
        # turn and candidate documents. A request admitted before a concurrent
        # policy change may finish; every new attempt must pass this check again.
        policy = self._require_capture_allowed(owner_actor)
        if consent_version is not None:
            if (policy.get("explicit") is not True or policy.get("version") != consent_version
                    or policy.get("policy_version") != "capture-consent-v1"
                    or policy.get("actor") != owner_actor or policy.get("state") != "active"
                    or policy.get("retention") != "durable" or policy.get("denied_categories") != []
                    or any(policy.get(key) != value for key, value in self.aggregates.scope.items())):
                raise PermissionError("current explicit capture consent required")
            # Include the binding in the immutable create digest so a replay
            # cannot adopt a different actor, consent version, or capture mode.
            binding = {"automatic_consent": {"actor": owner_actor, "version": consent_version}}
        turn = self.aggregates.create(turn_key, {**source, **binding}, request_id=request_id)
        result = []
        for ordinal, fact in enumerate(facts):
            ident = self._candidate_id(turn_id, ordinal, fact)
            row = self.aggregates.create(ident, {
                "turn_aggregate_id": turn_key,
                "turn_id": turn_id,
                "source_sha256": turn["payload"]["content_sha256"],
                "content": fact,
                "confirmation_sha256": _sha(fact),
                "memory_id": self._memory_id(ident),
                "owner_actor": owner_actor,
                "review_actor": None,
                **binding,
            }, request_id="enqueue-" + hashlib.sha256((request_id + ":" + ident).encode()).hexdigest())
            result.append(self._candidate(row))
        captured = {"turn_id": turn_id, "source_sha256": turn["payload"]["content_sha256"], "candidates": result}
        self._notify_captured(captured, automatic=consent_version is not None)
        return captured

    @staticmethod
    def _candidate(row: dict[str, Any]) -> dict[str, Any]:
        payload = row["payload"]
        status = payload.get("decision", "pending")
        if row["status"] == "reviewed" and status == "approved":
            status = "approved"
        return {"id": row["resource_id"], "status": status, "revision": row["revision"], **payload}

    def inspect(self, candidate_id: str) -> dict[str, Any]:
        return self._candidate(self.aggregates.get(candidate_id))

    def list(self, state: CandidateState = "pending", limit: int = 20, after: str | None = None) -> dict[str, Any]:
        """List metadata in ID order, scanning at most one bounded search window.

        Reuse next_after with the same state even if a page is empty. It marks
        the last checked ID, not a guarantee of another matching candidate.
        """
        if state not in ("pending", "approved", "rejected", "all"):
            raise ValueError("invalid candidate state")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("candidate list limit must be 1 through 50")
        if after is not None and (not isinstance(after, str) or not _CANDIDATE_ID.fullmatch(after)):
            raise ValueError("invalid candidate cursor")

        repo = self.aggregates
        filters = [{"term": {field: value}} for field, value in repo.scope.items()]
        filters.append({"prefix": {"resource_id": "candidate-"}})
        # A rejection is stored as a decision on a pending aggregate (legacy)
        # or on a reviewed aggregate (protected review). The indexed status
        # narrows the search, but only readback selects a state.
        if state == "approved":
            filters.append({"term": {"status": "reviewed"}})
        elif state == "pending":
            filters.append({"term": {"status": "pending"}})
        query: dict[str, Any] = {
            "size": _LIST_SCAN_LIMIT + 1, "track_total_hits": False,
            "query": {"bool": {"filter": filters}}, "sort": [{"resource_id": "asc"}],
            "_source": ["resource_id", "namespace", "workspace"],
        }
        if after is not None:
            query["search_after"] = [after]
        repo.verify()
        result = repo.backend._request("POST", "/_search?allow_partial_search_results=false", query)
        hit_group = result.get("hits") if isinstance(result, dict) else None
        hits = hit_group.get("hits") if isinstance(hit_group, dict) else None
        if (not isinstance(hits, list) or len(hits) > query["size"]
                or result.get("timed_out") is not False):
            raise RuntimeError("invalid candidate search response")

        candidates = []
        cursor = after
        checked = 0
        for hit in hits[:_LIST_SCAN_LIMIT]:
            source = hit.get("_source") if isinstance(hit, dict) else None
            ident = source.get("resource_id") if isinstance(source, dict) else None
            if (not isinstance(source, dict) or not isinstance(ident, str) or not _CANDIDATE_ID.fullmatch(ident)
                    or (cursor is not None and ident <= cursor)
                    or hit.get("sort") != [ident] or hit.get("_index") != repo.backend.index
                    or hit.get("_id") != repo._doc_id(ident)
                    or any(source.get(key) != value for key, value in repo.scope.items())):
                raise RuntimeError("candidate search scope or identity mismatch")
            # Use the aggregate's validated real-time GET, with the same index
            # identity check bracketing the batch rather than every read.
            doc = repo._read(ident)
            if doc is None:
                raise RuntimeError("candidate readback unavailable")
            row = doc["_source"]
            payload = row["payload"]
            decision = payload.get("decision", "pending")
            confirmation = payload.get("confirmation_sha256")
            content = payload.get("content")
            if (not isinstance(content, str) or _sha(content) != confirmation
                    or (row["status"], decision) not in (("pending", "pending"), ("pending", "rejected"),
                                                         ("reviewed", "approved"), ("reviewed", "rejected"))):
                raise RuntimeError("invalid candidate readback")
            checked += 1
            cursor = ident
            if state in ("all", decision):
                candidates.append({"id": ident, "status": decision, "revision": row["revision"],
                                   "confirmation_sha256": confirmation})
                if len(candidates) == limit:
                    break
        repo.verify()
        return {"candidates": candidates, "next_after": cursor if checked < len(hits) else None}

    def reject(self, candidate_id: str, *, actor: str, request_id: str,
               expected_revision: int | None = None) -> dict[str, Any]:
        row = self.aggregates.get(candidate_id)
        self._require_review_allowed(row)
        if row["status"] == "reviewed" or row["payload"].get("decision") == "rejected":
            if (row["payload"].get("decision") == "rejected" and row["audit"]
                    and row["audit"][-1].get("request_id") == request_id
                    and row["payload"].get("rejection_actor") == actor):
                return self._candidate(row)
            raise AggregateConflict("candidate is already decided")
        if expected_revision is not None and row["revision"] != expected_revision:
            raise AggregateConflict("candidate revision changed after review")
        if row["status"] != "pending":
            raise AggregateConflict("only pending candidates can be rejected")
        rejected = self.aggregates.update(candidate_id, expected_revision=row["revision"], changes={"rejection_actor": actor, "decision": "rejected"}, request_id=request_id)
        return self._candidate(rejected)

    def approve(self, candidate_id: str, confirmed_content_sha256: str, *, actor: str, request_id: str,
                expected_revision: int | None = None) -> dict[str, Any]:
        if not isinstance(confirmed_content_sha256, str) or len(confirmed_content_sha256) != 64 or any(c not in "0123456789abcdef" for c in confirmed_content_sha256):
            raise ValueError("confirmation must be lowercase SHA-256")
        row = self.aggregates.get(candidate_id)
        self._require_review_allowed(row)
        payload = row["payload"]
        if (confirmed_content_sha256 != payload["confirmation_sha256"]
                or _sha(payload["content"]) != confirmed_content_sha256):
            raise ValueError("confirmation hash does not match candidate content")
        if row["status"] == "reviewed":
            if (payload.get("review_actor") != actor or payload.get("confirmed_sha256") != confirmed_content_sha256
                    or not row["audit"] or row["audit"][-1].get("request_id") != request_id):
                raise AggregateConflict("candidate was reviewed with different confirmation")
            self._activate_memory(candidate_id)
            return self.inspect(candidate_id)
        if expected_revision is not None and row["revision"] != expected_revision:
            raise AggregateConflict("candidate revision changed after review")
        if row["status"] != "pending" or payload.get("decision") == "rejected":
            raise AggregateConflict("only pending candidates can be approved")
        memory_id = payload["memory_id"]
        try:
            self.aggregates.create(memory_id, {"candidate_id": candidate_id, "content": payload["content"], "confirmation_sha256": confirmed_content_sha256}, request_id="stage-" + candidate_id)
        except AggregateConflict:
            # Exact create replay is safe; mismatched ID binding still fails closed.
            staged = self.aggregates.get(memory_id)
            if staged["payload"].get("candidate_id") != candidate_id or staged["payload"].get("confirmation_sha256") != confirmed_content_sha256:
                raise
        reviewed = self.aggregates.review(candidate_id, expected_revision=row["revision"], actor=actor,
            request_id=request_id, changes={"review_actor": actor, "confirmed_sha256": confirmed_content_sha256,
                                             "decision": "approved"})
        self._activate_memory(candidate_id)
        return self._candidate(reviewed)

    def approve_authoritative(self, candidate_id: str, confirmed_content_sha256: str, authority: Any, *,
                              actor: str, request_id: str,
                              expected_revision: int | None = None) -> dict[str, Any]:
        """Review, then create/read back the ordinary authority record.

        Candidate review and authoritative memory are separate OpenSearch documents
        and cannot commit atomically. The deterministic authority request id makes
        retry safe after an uncertain response; a forgotten record stays forgotten.
        """
        if (authority.namespace, authority.workspace) != (self.aggregates.namespace, self.aggregates.workspace):
            raise ValueError("candidate and memory authority scopes must match")
        reviewed = self.approve(candidate_id, confirmed_content_sha256, actor=actor, request_id=request_id,
                                expected_revision=expected_revision)
        memory = authority.remember(reviewed["content"], promotion_source(candidate_id),
                                    PROMOTION_CATEGORY,
                                    request_id=promotion_request_id(candidate_id))
        if memory.get("content") != reviewed["content"] or memory.get("status") != "active":
            raise RuntimeError("authoritative promotion readback did not match reviewed content")
        return {**reviewed, "authority_memory_id": memory["id"],
                "authority_revision": memory["revision"], "authority_status": memory["status"]}

    def recover_authoritative(self, candidate_id: str, confirmed_content_sha256: str, authority: Any, *,
                              actor: str, request_id: str) -> dict[str, Any]:
        """Resume the same reviewed promotion; pass the original review request id."""
        return self.approve_authoritative(candidate_id, confirmed_content_sha256, authority,
                                         actor=actor, request_id=request_id)

    def _activate_memory(self, candidate_id: str) -> None:
        candidate = self.aggregates.get(candidate_id)
        if candidate["status"] != "reviewed":
            return
        payload = candidate["payload"]
        if (payload.get("decision") != "approved" or payload.get("confirmed_sha256") != payload.get("confirmation_sha256")
                or _sha(payload["content"]) != payload.get("confirmed_sha256")):
            raise RuntimeError("review confirmation binding is invalid")
        memory = self.aggregates.get(payload["memory_id"])
        if (memory["payload"].get("candidate_id") != candidate_id
                or memory["payload"].get("confirmation_sha256") != payload["confirmed_sha256"]
                or memory["payload"].get("content") != payload["content"]):
            raise RuntimeError("staged memory does not match reviewed candidate")
        if memory["status"] == "pending":
            self.aggregates.review(memory["resource_id"], expected_revision=memory["revision"],
                                   actor="promotion-service", request_id="activate-review-" + candidate_id,
                                   changes={"recallable": True})

    def recall(self, candidate_ids: list[str] | tuple[str, ...]) -> list[dict[str, Any]]:
        visible = []
        for candidate_id in candidate_ids:
            candidate = self.aggregates.get(candidate_id)
            payload = candidate["payload"]
            if candidate["status"] != "reviewed" or payload.get("decision") != "approved":
                continue
            if (payload.get("confirmed_sha256") != payload.get("confirmation_sha256")
                    or not isinstance(payload.get("content"), str)
                    or _sha(payload["content"]) != payload.get("confirmed_sha256")):
                continue
            try:
                memory = self.aggregates.get(payload["memory_id"])
            except ValueError:
                continue
            if (memory["status"] == "reviewed" and memory["payload"].get("candidate_id") == candidate_id
                    and memory["payload"].get("recallable") is True
                    and memory["payload"].get("content") == payload["content"]
                    and memory["payload"].get("confirmation_sha256") == payload["confirmed_sha256"]):
                visible.append({"id": memory["resource_id"], "candidate_id": candidate_id, "content": memory["payload"]["content"]})
        return visible

    def recover(self, candidate_ids: list[str] | tuple[str, ...] = ()) -> int:
        count = 0
        for candidate_id in candidate_ids:
            row = self.aggregates.get(candidate_id)
            if row["status"] == "reviewed":
                self._activate_memory(candidate_id)
                count += 1
        return count
