"""Scoped, single-document OpenSearch aggregates for transactional parity slices.

Use a dedicated NativeOpenSearchVectorStore index; do not point this at the
memory-authority index. Each aggregate, its create receipt, revisions, and audit
entries live in one strict-mapped document so CAS commits them atomically.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from threading import Lock
from typing import Any

from .native_search_backends import WriteConflict
from .temporal import instant_value


class AggregateConflict(WriteConflict):
    """A replay mismatch, stale revision, or lost OpenSearch CAS race."""


class AggregateNotFound(ValueError):
    """The scoped aggregate is absent, rather than unreadable."""


_SCHEMA = "palimpsest-scoped-aggregate-v1"
_SHA = re.compile(r"[a-f0-9]{64}\Z")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
        raise ValueError(f"invalid {field}")
    return value


class OpenSearchAggregate:
    """Atomic scoped aggregate repository over an OpenSearch-compatible backend.

    ``backend`` must target a dedicated index and provide ``_request``,
    ``index``, and ``_lifecycle_ack`` as NativeOpenSearchVectorStore does.
    Scope fields intentionally match OpenSearchAuthority (namespace/workspace).
    """

    def __init__(self, backend: Any, namespace: str, workspace: str):
        self.backend = backend
        self.namespace = _text(namespace, "namespace")
        self.workspace = _text(workspace, "workspace")
        self.scope = {"namespace": self.namespace, "workspace": self.workspace}
        self._pin: tuple[str, str] | None = None
        self._pin_lock = Lock()

    def _mapping(self) -> dict[str, Any]:
        props = {
            "schema": {"type": "keyword"},
            "namespace": {"type": "keyword"},
            "workspace": {"type": "keyword"},
            "resource_id": {"type": "keyword"},
            "revision": {"type": "integer"},
            "status": {"type": "keyword"},
            "created_at": {"type": "date"},
            "updated_at": {"type": "date"},
            "create_request_id": {"type": "keyword"},
            "create_digest": {"type": "keyword"},
            "payload": {"type": "object", "enabled": False},
            "audit": {"type": "object", "enabled": False},
        }
        return {"dynamic": "strict", "_meta": {"schema": _SCHEMA, **self.scope}, "properties": props}

    def initialize(self) -> None:
        result = self.backend._request("GET", "", allow_not_found=True)
        if isinstance(result, dict) and result.get("status") == 404:
            reply = self.backend._request("PUT", "", {
                "settings": {"index": {"knn": True, "knn.derived_source.enabled": False}},
                "mappings": self._mapping(),
            }, allow_already_exists=True)
            error = reply.get("error", {}) if isinstance(reply, dict) else {}
            concurrent = isinstance(error, dict) and error.get("type") == "resource_already_exists_exception"
            if not concurrent and (not isinstance(reply, dict) or reply.get("acknowledged") is not True):
                raise RuntimeError("OpenSearch did not acknowledge aggregate index creation")
        else:
            self._check_mapping(result)
        self.verify()

    def _check_mapping(self, result: Any) -> str:
        if not isinstance(result, dict) or set(result) != {self.backend.index}:
            raise ValueError("aggregate requires its configured concrete index")
        index = result[self.backend.index]
        settings = index.get("settings", {}).get("index", {})
        derived = settings.get("knn.derived_source.enabled", settings.get("knn.derived_source", {}).get("enabled"))
        if (index.get("aliases") != {} or index.get("mappings") != self._mapping()
                or settings.get("knn") not in (True, "true")
                or derived not in (False, "false")):
            raise ValueError("aggregate index schema, scope or settings do not match")
        uid = index.get("settings", {}).get("index", {}).get("uuid")
        if not isinstance(uid, str) or not uid:
            raise ValueError("aggregate index identity is unavailable")
        return uid

    def verify(self) -> None:
        index_uuid = self._check_mapping(self.backend._request("GET", ""))
        root = self.backend._request("GET", "/", root=True)
        cluster_uuid = root.get("cluster_uuid") if isinstance(root, dict) else None
        if (not isinstance(cluster_uuid, str) or not cluster_uuid or cluster_uuid == "_na_"
                or root.get("version", {}).get("distribution") != "opensearch"):
            raise ValueError("unverified OpenSearch aggregate cluster identity")
        observed = (cluster_uuid, index_uuid)
        with self._pin_lock:
            if self._pin is None:
                self._pin = observed
            elif self._pin != observed:
                raise RuntimeError("OpenSearch aggregate index or cluster changed")

    def _doc_id(self, resource_id: str) -> str:
        return _digest([self.namespace, self.workspace, _text(resource_id, "resource id")])

    def _read(self, resource_id: str) -> dict[str, Any] | None:
        ident = self._doc_id(resource_id)
        doc = self.backend._request("GET", "/_doc/" + ident, allow_not_found=True)
        if (isinstance(doc, dict) and doc.get("found") is False and doc.get("_id") == ident
                and doc.get("_index") == self.backend.index and "_source" not in doc and "error" not in doc):
            return None
        if not self._valid(doc, resource_id):
            raise RuntimeError("invalid scoped aggregate readback")
        return doc

    def _valid(self, doc: Any, resource_id: str) -> bool:
        if (not isinstance(doc, dict) or doc.get("_index") != self.backend.index
                or doc.get("_id") != self._doc_id(resource_id) or doc.get("found") is not True
                or type(doc.get("_seq_no")) is not int or doc["_seq_no"] < 0
                or type(doc.get("_primary_term")) is not int or doc["_primary_term"] < 1):
            return False
        row = doc.get("_source")
        if not (isinstance(row, dict) and row.get("schema") == _SCHEMA
                and all(row.get(k) == v for k, v in self.scope.items())
                and row.get("resource_id") == resource_id
                and type(row.get("revision")) is int and row["revision"] >= 1
                and row.get("status") in ("pending", "reviewed")
                and isinstance(row.get("payload"), dict) and isinstance(row.get("audit"), list)
                and len(row["audit"]) == row["revision"] - 1
                and isinstance(row.get("create_digest"), str) and _SHA.fullmatch(row["create_digest"])):
            return False
        start = instant_value(row.get("created_at"))
        end = instant_value(row.get("updated_at"))
        if start is None or end is None or start > end:
            return False
        last = start
        seen = set()
        try:
            _text(row.get("create_request_id"), "create request id")
            for revision, event in enumerate(row["audit"], 2):
                if not (isinstance(event, dict) and type(event.get("revision")) is int
                        and event["revision"] == revision and isinstance(event.get("digest"), str)
                        and _SHA.fullmatch(event["digest"]) and event.get("operation") in ("update", "review")):
                    return False
                event_id = _text(event.get("request_id"), "audit request id")
                instant = instant_value(event.get("created_at"))
                if event_id in seen or instant is None or not last <= instant <= end:
                    return False
                seen.add(event_id)
                last = instant
                if event["operation"] == "review":
                    _text(event.get("actor"), "actor")
                    if revision != row["revision"] or row["status"] != "reviewed":
                        return False
                elif event.get("actor") is not None:
                    return False
        except ValueError:
            return False
        reviewed = bool(row["audit"] and row["audit"][-1]["operation"] == "review")
        return last == end and reviewed == (row["status"] == "reviewed")

    def _public(self, row: dict[str, Any]) -> dict[str, Any]:
        return {key: row[key] for key in ("resource_id", "namespace", "workspace", "revision", "status", "created_at", "updated_at", "payload", "audit")}

    def get(self, resource_id: str) -> dict[str, Any]:
        self.verify()
        doc = self._read(resource_id)
        self.verify()
        if doc is None:
            raise AggregateNotFound("aggregate not available")
        return self._public(doc["_source"])

    def _write(self, resource_id: str, row: dict[str, Any], previous: dict[str, Any] | None) -> None:
        self.verify()
        ident = self._doc_id(resource_id)
        if previous is None:
            path = f"/_create/{ident}?refresh=wait_for&wait_for_active_shards=all"
            expected = ("created",)
        else:
            path = (f"/_doc/{ident}?refresh=wait_for&wait_for_active_shards=all"
                    f"&if_seq_no={previous['_seq_no']}&if_primary_term={previous['_primary_term']}")
            expected = ("updated",)
        try:
            response = self.backend._request("PUT", path, row, allow_conflict=True)
        except WriteConflict as exc:
            raise AggregateConflict(str(exc)) from exc
        self.backend._lifecycle_ack(response, ident, expected)
        self.verify()
        persisted = self._read(resource_id)
        if persisted is None or persisted["_source"] != row or any(persisted[k] != response[k] for k in ("_seq_no", "_primary_term")):
            raise RuntimeError("aggregate commit could not be confirmed by readback")

    def create(self, resource_id: str, payload: dict[str, Any], *, request_id: str) -> dict[str, Any]:
        resource_id = _text(resource_id, "resource id")
        request_id = _text(request_id, "request id")
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        digest = _digest(payload)
        self.verify()
        current = self._read(resource_id)
        if current is not None:
            row = current["_source"]
            if row.get("create_request_id") != request_id or row.get("create_digest") != digest:
                raise AggregateConflict("create request is already bound")
            return self._public(row)
        now = datetime.now(timezone.utc).isoformat()
        row = {"schema": _SCHEMA, **self.scope, "resource_id": resource_id, "revision": 1,
               "status": "pending", "created_at": now, "updated_at": now,
               "create_request_id": request_id, "create_digest": digest,
               "payload": payload, "audit": []}
        try:
            self._write(resource_id, row, None)
        except AggregateConflict:
            current = self._read(resource_id)
            if current is None:
                raise
            saved = current["_source"]
            if saved.get("create_request_id") != request_id or saved.get("create_digest") != digest:
                raise AggregateConflict("create request is already bound") from None
            return self._public(saved)
        return self._public(row)

    def update(self, resource_id: str, *, expected_revision: int, changes: dict[str, Any], request_id: str) -> dict[str, Any]:
        return self._mutate(resource_id, expected_revision, changes, request_id, "update", None)

    def review(self, resource_id: str, *, expected_revision: int, actor: str, request_id: str,
               changes: dict[str, Any] | None = None) -> dict[str, Any]:
        actor = _text(actor, "actor")
        return self._mutate(resource_id, expected_revision, {} if changes is None else changes,
                            request_id, "review", actor)

    def _mutate(self, resource_id: str, expected_revision: int, changes: dict[str, Any], request_id: str,
                operation: str, actor: str | None) -> dict[str, Any]:
        resource_id = _text(resource_id, "resource id")
        request_id = _text(request_id, "request id")
        if type(expected_revision) is not int or expected_revision < 1 or not isinstance(changes, dict):
            raise ValueError("invalid revision or changes")
        digest = _digest([operation, changes, actor])
        self.verify()
        current = self._read(resource_id)
        if current is None:
            raise ValueError("aggregate not available")
        old = current["_source"]
        for event in old["audit"]:
            if event.get("request_id") == request_id:
                if event.get("digest") != digest or event["revision"] != expected_revision + 1:
                    raise AggregateConflict("request id is already bound")
                return self._public(old)
        if old["revision"] != expected_revision:
            raise AggregateConflict("aggregate revision changed; inspect before retrying")
        if operation == "review" and old["status"] != "pending":
            raise AggregateConflict("only pending aggregates can be reviewed")
        if operation == "update" and old["status"] == "reviewed":
            raise AggregateConflict("reviewed aggregates are immutable")
        payload = {**old["payload"], **changes}
        now = datetime.now(timezone.utc).isoformat()
        event = {"request_id": request_id, "digest": digest, "operation": operation,
                 "actor": actor, "revision": expected_revision + 1, "created_at": now}
        row = {**old, "revision": expected_revision + 1, "updated_at": now, "payload": payload,
               "status": "reviewed" if operation == "review" else old["status"],
               "audit": [*old["audit"], event]}
        self._write(resource_id, row, current)
        return self._public(row)
