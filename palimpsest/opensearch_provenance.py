"""Native, scoped evidence and source-revalidation records for OpenSearch.

This is a standalone parity primitive. It does not update memory adapters or
claim a transaction across evidence and authoritative memory documents.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .opensearch_aggregate import AggregateConflict, OpenSearchAggregate


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


class OpenSearchProvenanceService:
    """Store append-only evidence and CAS-updated lifecycle metadata in scoped docs."""

    def __init__(self, backend: Any, namespace: str, workspace: str):
        self.backend = backend
        self.aggregates = OpenSearchAggregate(backend, namespace, workspace)
        self.namespace = namespace
        self.workspace = workspace

    def initialize(self) -> None:
        self.aggregates.initialize()

    def append(self, evidence_id: str, *, content: str, source: str,
               provenance: dict[str, Any] | None = None, source_id: str | None = None,
               request_id: str) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip() or not isinstance(source, str) or not source.strip():
            raise ValueError("content and source are required")
        if provenance is None:
            provenance = {}
        if not isinstance(provenance, dict):
            raise ValueError("provenance must be an object")
        if source_id is not None and (not isinstance(source_id, str) or not source_id.strip()):
            raise ValueError("invalid source id")
        payload = {"kind": "evidence", "content": content, "source": source,
                   "source_id": source_id, "provenance": provenance,
                   "evidence_digest": _sha([self.namespace, self.workspace, source, content, source_id, provenance]),
                   "status": "active", "stale_status": "current", "events": []}
        row = self.aggregates.create(evidence_id, payload, request_id=request_id)
        return self._public(row)

    def _public(self, row: dict[str, Any]) -> dict[str, Any]:
        payload = row["payload"]
        return {"id": row["resource_id"], "namespace": row["namespace"],
                "workspace": row["workspace"], "revision": row["revision"],
                "status": payload["status"], "created_at": row["created_at"],
                "updated_at": row["updated_at"], "stale_status": payload.get("stale_status", "unverifiable"),
                "immutable": True, "digest_verified": True}

    def _verified_row(self, evidence_id: str) -> dict[str, Any]:
        row = self.aggregates.get(evidence_id)
        payload = row['payload']
        if (payload.get('kind') != 'evidence' or not isinstance(payload.get('provenance'), dict)
                or not isinstance(payload.get('events'), list)
                or payload.get('status') not in ('active', 'closed')
                or payload.get('stale_status') not in ('current', 'superseded', 'unverifiable', 'revalidated')
                or _sha([self.namespace, self.workspace, payload.get('source'), payload.get('content'),
                         payload.get('source_id'), payload.get('provenance')]) != payload.get('evidence_digest')):
            raise RuntimeError('evidence integrity verification failed')
        return row

    def read(self, evidence_id: str, *, authoritative_source: dict[str, Any] | None = None) -> dict[str, Any]:
        row = self._verified_row(evidence_id)
        payload = row["payload"]
        if payload["status"] != "active" or payload.get("stale_status") not in ("current", "revalidated"):
            raise AggregateConflict("evidence is stale or unavailable")
        if authoritative_source is not None:
            if not isinstance(authoritative_source, dict):
                raise ValueError("authoritative source must be an object")
            source_binding = {"source_id": payload.get("source_id"),
                              "source_hash": payload.get("provenance", {}).get("source_hash"),
                              "source_version": payload.get("provenance", {}).get("source_version")}
            if source_binding != {key: authoritative_source.get(key) for key in source_binding}:
                raise AggregateConflict("authoritative source binding mismatch")
        return {**self._public(row), "content": payload["content"], "source": payload["source"],
                "source_id": payload.get("source_id"), "provenance": payload["provenance"],
                "events": payload["events"]}

    def list(self, *, limit: int = 50, after: str | None = None,
             include_ineligible: bool = False) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 500 or type(include_ineligible) is not bool:
            raise ValueError("invalid evidence list limit or lifecycle selector")
        self.aggregates.verify()
        cursor = after
        rows = []
        while len(rows) <= limit:
            query = {"size": 500, "query": {"bool": {"filter": [
                {"term": {"namespace": self.namespace}}, {"term": {"workspace": self.workspace}}]}},
                "sort": [{"resource_id": "asc"}], "_source": ["namespace", "workspace", "resource_id"]}
            if cursor is not None:
                query["search_after"] = [cursor]
            response = self.backend._request("POST", "/_search", query)
            hits = response.get("hits", {}).get("hits") if isinstance(response, dict) else None
            if not isinstance(hits, list):
                raise RuntimeError("invalid scoped evidence enumeration")
            for hit in hits:
                src = hit.get("_source", {})
                if (hit.get("_index") != self.backend.index or not isinstance(hit.get("_id"), str)
                        or src.get("namespace") != self.namespace or src.get("workspace") != self.workspace
                        or not isinstance(src.get("resource_id"), str)
                        or hit['_id'] != self.aggregates._doc_id(src['resource_id'])
                        or (cursor is not None and src["resource_id"] <= cursor)):
                    raise RuntimeError("evidence enumeration scope mismatch")
                cursor = src["resource_id"]
                current = self._verified_row(cursor)
                payload = current['payload']
                if include_ineligible or (payload['status'] == 'active'
                                          and payload['stale_status'] in ('current', 'revalidated')):
                    rows.append(self._public(current))
                    if len(rows) > limit:
                        break
            if len(rows) > limit or len(hits) < 500:
                break
        more = len(rows) > limit
        rows = rows[:limit]
        return {"results": rows, "next_after": rows[-1]["id"] if more and rows else None,
                "content_included": False, "provenance_included": False}

    def verify(self) -> dict[str, Any]:
        checked = 0
        invalid = []
        # Verification enumerates all scoped evidence using stable keyset pages.
        cursor = None
        while True:
            page = self.list(limit=500, after=cursor, include_ineligible=True)
            ids = [r["id"] for r in page["results"]]
            for ident in ids:
                try:
                    self._verified_row(ident)
                except (RuntimeError, ValueError):
                    invalid.append(ident)
                checked += 1
            if page["next_after"] is None:
                break
            cursor = page["next_after"]
        return {"valid": not invalid, "count": checked, "invalid_ids": invalid,
                "content_included": False}

    def stale_revalidate(self, evidence_id: str, *, source_ref: str | None = None,
                         source_hash: str | None = None, source_version: str | None = None,
                         request_id: str) -> dict[str, Any]:
        if not (source_ref or source_hash or source_version):
            raise ValueError("source reference, hash, or version is required")
        row = self._verified_row(evidence_id)
        payload = row["payload"]
        if payload["status"] != "active":
            raise AggregateConflict("evidence is not active")
        prior = {"source": payload["source"], "provenance": payload["provenance"]}
        p = prior["provenance"]
        binding_hash = p.get("source_hash")
        binding_version = p.get("source_version")
        ref_conflict = bool(source_ref and prior["source"] and source_ref != prior["source"])
        if source_hash:
            if not binding_hash:
                outcome = "unverifiable"
            elif source_hash != binding_hash:
                outcome = "superseded"
            elif ref_conflict:
                outcome = "unverifiable"
            else:
                outcome = "revalidated"
        elif source_version:
            if not binding_version:
                outcome = "unverifiable"
            elif source_version != binding_version:
                outcome = "superseded"
            elif ref_conflict:
                outcome = "unverifiable"
            else:
                outcome = "revalidated"
        else:
            outcome = "unverifiable"
        result = {"id": evidence_id, "outcome": outcome, "eligible": outcome == "revalidated",
                  "stale_suppressed": outcome != "revalidated", "policy_version": "stale-revalidation-v2"}
        digest = _sha([source_ref, source_hash, source_version, result])
        old = self.aggregates.get(evidence_id)
        payload = old["payload"]
        for event in payload["events"]:
            if event["request_id"] == request_id:
                if event["digest"] != digest:
                    raise AggregateConflict("request id is already bound")
                return event["result"]
        if payload["status"] != "active":
            raise AggregateConflict("evidence is not active")
        event = {"request_id": request_id, "digest": digest, "result": result,
                 "source_ref": source_ref, "source_hash": source_hash,
                 "source_version": source_version, "event_type": "stale_revalidation"}
        updated = {**payload, "stale_status": outcome, "events": [*payload["events"], event]}
        self.aggregates.update(evidence_id, expected_revision=old["revision"],
                               changes=updated, request_id=request_id)
        return result

    def close(self, evidence_id: str, *, request_id: str) -> dict[str, Any]:
        old = self.aggregates.get(evidence_id)
        if old["payload"]["status"] == "closed":
            return self._public(old)
        payload = {**old["payload"], "status": "closed"}
        row = self.aggregates.update(evidence_id, expected_revision=old["revision"],
                                     changes=payload, request_id=request_id)
        return self._public(row)
