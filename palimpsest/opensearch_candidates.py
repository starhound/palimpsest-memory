"""Capture and review application service over scoped OpenSearch aggregates.

Promotion is deliberately a two-document protocol: memory is created hidden,
then the candidate is reviewed with the confirmation hash, then memory is
activated. Recall checks both documents, so interruption cannot expose an
unconfirmed proposal. ``recover`` completes only reviewed promotions.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .opensearch_aggregate import AggregateConflict, OpenSearchAggregate


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class OpenSearchCandidateService:
    def __init__(self, aggregates: OpenSearchAggregate):
        self.aggregates = aggregates

    def _candidate_id(self, turn_id: str, ordinal: int, content: str) -> str:
        key = json.dumps([turn_id, ordinal, _sha(content)], separators=(",", ":"))
        return "candidate-" + hashlib.sha256(key.encode()).hexdigest()

    @staticmethod
    def _memory_id(candidate_id: str) -> str:
        return "memory-" + hashlib.sha256(candidate_id.encode()).hexdigest()

    def capture(self, turn_id: str, content: str, facts: list[str] | tuple[str, ...], *, request_id: str) -> dict[str, Any]:
        if not isinstance(turn_id, str) or not turn_id.strip() or len(turn_id) > 200:
            raise ValueError("invalid turn_id")
        if not isinstance(content, str) or not content.strip() or len(content) > 32768:
            raise ValueError("invalid source content")
        if not isinstance(facts, (list, tuple)) or not facts or len(facts) > 100:
            raise ValueError("facts must contain 1 to 100 statements")
        if any(not isinstance(f, str) or not f.strip() or len(f) > 32768 for f in facts):
            raise ValueError("each fact must be nonempty bounded text")
        turn_key = "turn-" + hashlib.sha256(turn_id.encode()).hexdigest()
        turn = self.aggregates.create(turn_key, {"turn_id": turn_id, "content": content,
                                      "content_sha256": _sha(content),
                                      "candidate_digests": [_sha(fact) for fact in facts]}, request_id=request_id)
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
                "review_actor": None,
            }, request_id="enqueue-" + hashlib.sha256((request_id + ":" + ident).encode()).hexdigest())
            result.append(self._candidate(row))
        return {"turn_id": turn_id, "source_sha256": turn["payload"]["content_sha256"], "candidates": result}

    @staticmethod
    def _candidate(row: dict[str, Any]) -> dict[str, Any]:
        payload = row["payload"]
        status = payload.get("decision", "pending")
        if row["status"] == "reviewed" and status == "approved":
            status = "approved"
        return {"id": row["resource_id"], "status": status, "revision": row["revision"], **payload}

    def inspect(self, candidate_id: str) -> dict[str, Any]:
        return self._candidate(self.aggregates.get(candidate_id))

    def reject(self, candidate_id: str, *, actor: str, request_id: str) -> dict[str, Any]:
        row = self.aggregates.get(candidate_id)
        if row["status"] == "reviewed" or row["payload"].get("decision") == "rejected":
            if (row["payload"].get("decision") == "rejected" and row["audit"]
                    and row["audit"][-1].get("request_id") == request_id
                    and row["payload"].get("rejection_actor") == actor):
                return self._candidate(row)
            raise AggregateConflict("candidate is already decided")
        if row["status"] != "pending":
            raise AggregateConflict("only pending candidates can be rejected")
        rejected = self.aggregates.update(candidate_id, expected_revision=row["revision"], changes={"rejection_actor": actor, "decision": "rejected"}, request_id=request_id)
        return self._candidate(rejected)

    def approve(self, candidate_id: str, confirmed_content_sha256: str, *, actor: str, request_id: str) -> dict[str, Any]:
        if not isinstance(confirmed_content_sha256, str) or len(confirmed_content_sha256) != 64 or any(c not in "0123456789abcdef" for c in confirmed_content_sha256):
            raise ValueError("confirmation must be lowercase SHA-256")
        row = self.aggregates.get(candidate_id)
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
                              actor: str, request_id: str) -> dict[str, Any]:
        """Review, then create/read back the ordinary authority record.

        Candidate review and authoritative memory are separate OpenSearch documents
        and cannot commit atomically. The deterministic authority request id makes
        retry safe after an uncertain response; a forgotten record stays forgotten.
        """
        if (authority.namespace, authority.workspace) != (self.aggregates.namespace, self.aggregates.workspace):
            raise ValueError("candidate and memory authority scopes must match")
        reviewed = self.approve(candidate_id, confirmed_content_sha256, actor=actor, request_id=request_id)
        promotion_request_id = "candidate-promotion:" + candidate_id
        memory = authority.remember(reviewed["content"], "candidate-review:" + candidate_id,
                                    "general", request_id=promotion_request_id)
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
