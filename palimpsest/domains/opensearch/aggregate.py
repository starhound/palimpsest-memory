"""Scoped, single-document OpenSearch aggregates for transactional parity slices.

Use a dedicated NativeOpenSearchVectorStore index; do not point this at the
memory-authority index. Each aggregate, its create receipt, revisions, and audit
entries live in one strict-mapped document so CAS commits them atomically.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
from datetime import datetime, timezone
from threading import Lock
from typing import Any

from palimpsest.native_search_backends import WriteConflict
from palimpsest.temporal import instant_value


class AggregateConflict(WriteConflict):
    """A replay mismatch, stale revision, or lost OpenSearch CAS race."""


class AggregateCommitUnprovable(AggregateConflict):
    """The storage boundary cannot prove an atomic deadline-guarded commit."""


class AggregateCommitDeadlineExceeded(AggregateConflict):
    """The storage boundary observed the commit deadline at or after expiry."""


class AggregateNotFound(ValueError):
    """The scoped aggregate is absent, rather than unreadable."""


class AggregateEvidenceKeyUnavailable(AggregateCommitUnprovable):
    """No authority-only secret is configured to authenticate commit evidence."""


_SCHEMA = "palimpsest-scoped-aggregate-v1"
COMMIT_EVIDENCE_VERSION = "palimpsest-authority-ack-evidence-v1"
# Historical alias retained for callers importing the old constant name.
COMMIT_BOUNDARY_PROOF_VERSION = COMMIT_EVIDENCE_VERSION
EVIDENCE_KEY_BYTES = 32
_SHA = re.compile(r"[a-f0-9]{64}\Z")


def load_evidence_key_file(path: str) -> bytes:
    """Read an operator-owned private raw 32-byte key for commit evidence.

    Mirrors the attribution key file contract: never create or rewrite it,
    refuse shared permissions, symlinks, hard links, non-regular files and
    concurrent modification, and never echo the path or key material.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1
                    or info.st_size != EVIDENCE_KEY_BYTES):
                raise ValueError()
            key = stream.read(EVIDENCE_KEY_BYTES + 1)
            after = os.fstat(stream.fileno())
            if len(key) != EVIDENCE_KEY_BYTES or after.st_ctime_ns != info.st_ctime_ns:
                raise ValueError()
    except (OSError, ValueError):
        raise ValueError(
            "protected proposal evidence requires an operator-owned private "
            "raw 32-byte key file") from None
    return key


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

    def __init__(self, backend: Any, namespace: str, workspace: str, *,
                 evidence_key: bytes | None = None):
        self.backend = backend
        self.namespace = _text(namespace, "namespace")
        self.workspace = _text(workspace, "workspace")
        self.scope = {"namespace": self.namespace, "workspace": self.workspace}
        if evidence_key is not None and (
                type(evidence_key) is not bytes or len(evidence_key) != EVIDENCE_KEY_BYTES):
            raise ValueError("aggregate evidence key must be 32 raw private bytes")
        self._evidence_secret = evidence_key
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

    def get_versioned(self, resource_id: str) -> tuple[dict[str, Any], dict[str, int]]:
        """Return the public row plus the storage version token for exact binding."""
        row, meta = self._get_versioned_internal(resource_id)
        return row, meta

    def _get_versioned_internal(self, resource_id: str) -> tuple[dict[str, Any], dict[str, int]]:
        self.verify()
        doc = self._read(resource_id)
        self.verify()
        if doc is None:
            raise AggregateNotFound("aggregate not available")
        return self._public(doc["_source"]), {
            "seq_no": doc["_seq_no"], "primary_term": doc["_primary_term"]}

    def _evidence_key(self) -> bytes:
        """Derive the authority-only evidence MAC key bound to this storage.

        The HMAC key comes from a dedicated operator-supplied private raw
        32-byte key that only the authority process can read and that is kept
        outside mutable OpenSearch storage and independent of OpenSearch
        authentication.  Namespace/workspace and the verified cluster/index
        identity are bound into the derivation so a proof cannot be replayed
        across aggregates or scopes.  Public storage identity and storage
        credentials are never used as key material; without the dedicated key
        this fails closed.
        """
        self.verify()
        pinned = self._pin
        if pinned is None:  # pragma: no cover - verify() always pins first
            raise AggregateEvidenceKeyUnavailable("aggregate storage is not verified")
        secret = self._evidence_secret
        if secret is None:
            raise AggregateEvidenceKeyUnavailable(
                "protected review unavailable: no authority evidence key")
        binding = json.dumps([
            "palimpsest-authority-ack-evidence-key-v2",
            self.namespace, self.workspace, self.backend.index,
            pinned[0], pinned[1],
        ], ensure_ascii=True, separators=(",", ":")).encode("ascii")
        return hmac.new(secret, binding, hashlib.sha256).digest()

    def require_commit_evidence_key(self) -> None:
        """Fail closed before creating a claim unless a trustworthy key exists."""
        self._evidence_key()

    def commit_evidence_key_id(self) -> str:
        """Return a non-secret fingerprint of the configured authority key."""
        key = self._evidence_key()
        return hmac.new(
            key, b"palimpsest-authority-ack-evidence-key-id-v1", hashlib.sha256
        ).hexdigest()

    def _evidence_attestation(self, body: dict[str, Any]) -> str:
        message = json.dumps(
            ["palimpsest-authority-ack-evidence-v1", body],
            sort_keys=True, ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")
        return hmac.new(self._evidence_key(), message, hashlib.sha256).hexdigest()

    def attest_commit_evidence(self, payload: dict[str, Any]) -> str:
        """Return the attestation for an authority-observed commit evidence payload."""
        if not isinstance(payload, dict):
            raise ValueError("evidence payload must be an object")
        body = {key: value for key, value in payload.items() if key != "attestation"}
        return self._evidence_attestation(body)

    def verify_commit_evidence_attestation(self, payload: dict[str, Any]) -> bool:
        """Verify the authority-observation attestation without trusting the row."""
        if not isinstance(payload, dict):
            return False
        attestation = payload.get("attestation")
        if not isinstance(attestation, str) or _SHA.fullmatch(attestation) is None:
            return False
        body = {key: value for key, value in payload.items() if key != "attestation"}
        try:
            expected = self._evidence_attestation(body)
        except (RuntimeError, ValueError, TypeError):
            return False
        return hmac.compare_digest(attestation, expected)

    def _write(self, resource_id: str, row: dict[str, Any], previous: dict[str, Any] | None
               ) -> tuple[dict[str, Any], dict[str, Any]]:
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
        if persisted is None or any(persisted[k] != response[k] for k in ("_seq_no", "_primary_term")):
            raise RuntimeError("aggregate commit could not be confirmed by readback")
        saved = persisted["_source"]
        if saved != row:
            raise RuntimeError("aggregate commit could not be confirmed by readback")
        return saved, persisted

    def list(self, *, limit: int = 50, after: str | None = None) -> dict[str, Any]:
        """List scoped aggregates in stable resource-id order with a bounded page."""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("aggregate list limit must be 1 through 500")
        if after is not None:
            after = _text(after, "aggregate cursor")
        self.verify()
        body = {
            "size": limit + 1,
            "track_total_hits": False,
            "query": {"bool": {"filter": [
                {"term": {"namespace": self.namespace}},
                {"term": {"workspace": self.workspace}},
            ]}},
            "sort": [{"resource_id": "asc"}],
            "_source": True,
        }
        if after is not None:
            body["search_after"] = [after]
        response = self.backend._request("POST", "/_search", body)
        hits = response.get("hits", {}).get("hits") if isinstance(response, dict) else None
        if (response.get("timed_out") is not False or response.get("terminated_early") is not False
                or not isinstance(response.get("_shards"), dict)
                or response["_shards"].get("failed") != 0 or not isinstance(hits, list)
                or len(hits) > limit + 1):
            raise RuntimeError("aggregate list could not be verified")
        rows = []
        for hit in hits[:limit]:
            source = hit.get("_source") if isinstance(hit, dict) else None
            ident = source.get("resource_id") if isinstance(source, dict) else None
            if (not isinstance(ident, str) or (after is not None and ident <= after)
                    or not self._valid({**hit, "found": True}, ident)):
                raise RuntimeError("aggregate list returned an invalid scoped row")
            rows.append(self._public(source))
        more = len(hits) > limit
        return {"results": rows, "has_more": more,
                "next_after": rows[-1]["resource_id"] if more and rows else None}

    def create(self, resource_id: str, payload: dict[str, Any], *, request_id: str,
               deadline=None, include_commit_meta: bool = False):
        resource_id = _text(resource_id, "resource id")
        request_id = _text(request_id, "request id")
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        if deadline is not None:
            # Deadline enforcement is at the authority-observed durable
            # acknowledgement boundary, not a storage-injected predicate.
            raise AggregateCommitUnprovable(
                "use the authority-observed acknowledgement decision boundary")
        digest = _digest(payload)
        self.verify()
        current = self._read(resource_id)
        if current is not None:
            row = current["_source"]
            if row.get("create_request_id") != request_id or row.get("create_digest") != digest:
                raise AggregateConflict("create request is already bound")
            result = self._public(row)
            if include_commit_meta:
                return result, {"created": False, "seq_no": current["_seq_no"],
                                "primary_term": current["_primary_term"]}
            return result
        now = datetime.now(timezone.utc).isoformat()
        row = {"schema": _SCHEMA, **self.scope, "resource_id": resource_id, "revision": 1,
               "status": "pending", "created_at": now, "updated_at": now,
               "create_request_id": request_id, "create_digest": digest,
               "payload": payload, "audit": []}
        try:
            saved, persisted = self._write(resource_id, row, None)
        except AggregateConflict:
            current = self._read(resource_id)
            if current is None:
                raise
            saved = current["_source"]
            if saved.get("create_request_id") != request_id or saved.get("create_digest") != digest:
                raise AggregateConflict("create request is already bound") from None
            if include_commit_meta:
                return self._public(saved), {"created": False, "seq_no": current["_seq_no"],
                                             "primary_term": current["_primary_term"]}
            return self._public(saved)
        result = self._public(saved)
        if include_commit_meta:
            return result, {"created": True, "seq_no": persisted["_seq_no"],
                            "primary_term": persisted["_primary_term"]}
        return result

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
