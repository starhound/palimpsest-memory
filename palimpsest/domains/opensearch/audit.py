"""Scoped append-only audit chains stored as one OpenSearch CAS aggregate.

This primitive guarantees serialization only within its dedicated chain document;
it does not make audit writes atomic with unrelated memory documents. Retain signed
checkpoints outside the cluster to detect a valid-looking rewritten or truncated chain.
"""
from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from palimpsest.opensearch_aggregate import AggregateConflict, AggregateNotFound, OpenSearchAggregate

VERSION = "audit-chain-v1"
_FIELDS = ("sequence", "request_id", "principal", "operation", "resource", "outcome", "created_at", "details")
_RESOURCE = "palimpsest-audit-chain-v1"
_MAX_EVENTS = 10_000


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def _event_hash(event: dict[str, Any]) -> str:
    return hashlib.sha256(b"palimpsest-audit-event-v1\0" + _canonical({k: event[k] for k in _FIELDS})).hexdigest()


def _link_hash(sequence: int, previous: str | None, digest: str) -> str:
    return hashlib.sha256(b"palimpsest-audit-link-v1\0" + _canonical({"sequence": sequence, "previous": previous, "event_hash": digest})).hexdigest()


def _crypto():
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )
    except ImportError as exc:
        raise RuntimeError("signed checkpoints require cryptography") from exc
    return serialization, Ed25519PrivateKey, Ed25519PublicKey


def _key_id(public: Any) -> str:
    serialization, _, _ = _crypto()
    raw = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()


def _sign(payload: dict[str, Any], private_pem: bytes | str) -> dict[str, Any]:
    serialization, private_type, _ = _crypto()
    pem = private_pem.encode() if isinstance(private_pem, str) else private_pem
    private = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(private, private_type):
        raise ValueError("checkpoint key must be Ed25519")
    payload = {**payload, "algorithm": "Ed25519", "key_id": _key_id(private.public_key())}
    signature = private.sign(b"palimpsest-audit-checkpoint-v1\0" + _canonical(payload))
    return {"payload": payload, "signature": base64.b64encode(signature).decode("ascii")}


class OpenSearchAuditChain:
    """Native scoped chain. Each append is a single-document OpenSearch CAS."""
    def __init__(self, backend: Any, namespace: str, workspace: str):
        self.repository = OpenSearchAggregate(backend, namespace, workspace)
        self.backend = backend
        self.namespace, self.workspace = namespace, workspace

    def initialize(self) -> None:
        self.repository.initialize()

    def _load(self):
        try:
            row = self.repository.get(_RESOURCE)
        except AggregateNotFound:
            return None
        payload = row["payload"]
        if payload.get("kind") != "audit_chain" or not isinstance(payload.get("events"), list):
            raise RuntimeError("invalid audit chain aggregate")
        return row

    def _identity(self) -> dict[str, str]:
        index_uuid = self.repository._check_mapping(self.backend._request("GET", ""))
        root = self.backend._request("GET", "/", root=True)
        cluster_uuid = root.get("cluster_uuid") if isinstance(root, dict) else None
        if not isinstance(cluster_uuid, str) or not cluster_uuid or cluster_uuid == "_na_":
            raise ValueError("unverified OpenSearch audit cluster identity")
        return {"cluster_id": cluster_uuid, "index_id": index_uuid}

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(event, dict):
            raise ValueError("audit event must be an object")
        required = ("request_id", "principal", "operation", "resource", "outcome")
        if any(not isinstance(event.get(k), str) or not event[k].strip() for k in required):
            raise ValueError("audit event fields must be non-empty strings")
        details = event.get("details", {})
        if not isinstance(details, dict):
            raise ValueError("audit details must be an object")
        # Whitelist content-free metadata: arbitrary text/payload fields are refused.
        if any(not isinstance(k, str) or not (k.endswith("_sha256") or k.endswith("_id") or k.endswith("_count")) for k in details):
            raise ValueError("audit details may contain only digest, id, and count fields")
        for key, value in details.items():
            if key.endswith("_sha256") and (not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value)):
                raise ValueError("audit digests must be lowercase SHA-256 hex")
            if key.endswith("_count") and type(value) is not int:
                raise ValueError("audit counts must be integers")
            if key.endswith("_id") and (not isinstance(value, str) or not value or len(value) > 256 or any(c.isspace() for c in value)):
                raise ValueError("audit identifiers must be opaque tokens")
        created = datetime.now(timezone.utc).isoformat()
        for _ in range(8):
            row = self._load()
            old_events = row["payload"]["events"] if row else []
            if len(old_events) >= _MAX_EVENTS:
                raise OverflowError("audit chain reached its single-document event limit; archive and rotate externally")
            seq = len(old_events) + 1
            record = {"sequence": seq, "request_id": event["request_id"], "principal": event["principal"],
                      "operation": event["operation"], "resource": event["resource"], "outcome": event["outcome"],
                      "created_at": created, "details": details}
            for old in old_events:
                if old.get("request_id") == record["request_id"]:
                    if {k: old.get(k) for k in ("request_id", "principal", "operation", "resource", "outcome", "details")} == {k: record[k] for k in ("request_id", "principal", "operation", "resource", "outcome", "details")}:
                        return {"sequence": old["sequence"], "entry_hash": old["entry_hash"], "previous_hash": old["previous_hash"]}
                    raise AggregateConflict("audit request id already bound")
            previous = old_events[-1]["entry_hash"] if old_events else None
            digest = _event_hash(record)
            record.update(previous_hash=previous, event_hash=digest, entry_hash=_link_hash(seq, previous, digest))
            new_payload = {"kind": "audit_chain", "events": [*old_events, record]}
            try:
                if row is None:
                    self.repository.create(_RESOURCE, new_payload, request_id="audit-chain-init")
                else:
                    self.repository.update(_RESOURCE, expected_revision=row["revision"], changes=new_payload,
                                           request_id="audit-append-" + record["request_id"])
            except AggregateConflict:
                continue
            except RuntimeError:
                # A concurrent append may advance the aggregate after our CAS
                # commits but before its strict readback. Resolve that
                # ambiguous acknowledgment by request id; never report success
                # unless the exact append is present in the authoritative chain.
                confirmed = self._load()
                if confirmed is not None:
                    for saved in confirmed["payload"]["events"]:
                        if saved.get("request_id") == record["request_id"]:
                            same_request = all(saved.get(k) == record[k] for k in (
                                "request_id", "principal", "operation", "resource", "outcome", "details"))
                            if not same_request:
                                raise AggregateConflict("audit request id already bound") from None
                            return {"sequence": saved["sequence"], "entry_hash": saved["entry_hash"],
                                    "previous_hash": saved["previous_hash"]}
                raise
            return {"sequence": seq, "entry_hash": record["entry_hash"], "previous_hash": previous}
        raise AggregateConflict("audit append contention exceeded retry bound")

    def read(self) -> list[dict[str, Any]]:
        row = self._load()
        return [] if row is None else [dict(e) for e in row["payload"]["events"]]

    def verify(self, checkpoint: dict[str, Any] | None = None, public_key: bytes | str | None = None) -> dict[str, Any]:
        events = self.read()
        result = {"version": VERSION, "scope": {"namespace": self.namespace, "workspace": self.workspace},
                  "valid": True, "anchored": False, "event_count": len(events),
                  "head_hash": events[-1]["entry_hash"] if events else None,
                  "head_event_id": len(events) if events else None, "content_included": False}
        previous = None
        try:
            for seq, event in enumerate(events, 1):
                if (not isinstance(event, dict) or event.get("sequence") != seq or event.get("previous_hash") != previous
                        or event.get("event_hash") != _event_hash(event)
                        or event.get("entry_hash") != _link_hash(seq, previous, event["event_hash"])):
                    return {**result, "valid": False, "reason": "audit chain mismatch", "sequence": seq}
                previous = event["entry_hash"]
        except (KeyError, TypeError, ValueError):
            return {**result, "valid": False, "reason": "malformed audit chain"}
        if checkpoint is not None:
            try:
                serialization, _, public_type = _crypto()
                pem = public_key.encode() if isinstance(public_key, str) else public_key
                pub = serialization.load_pem_public_key(pem) if pem else None
                payload = checkpoint["payload"]
                sig = base64.b64decode(checkpoint["signature"], validate=True)
                pub.verify(sig, b"palimpsest-audit-checkpoint-v1\0" + _canonical(payload))
                count = payload["event_count"]
                if (not isinstance(pub, public_type) or payload.get("algorithm") != "Ed25519" or payload.get("key_id") != _key_id(pub)
                    or payload.get("version") != VERSION or payload.get("namespace") != self.namespace
                    or payload.get("workspace") != self.workspace or payload.get("cluster_id") != self._identity()["cluster_id"]
                    or payload.get("index_id") != self._identity()["index_id"] or type(count) is not int or not 0 <= count <= len(events)
                    or payload.get("head_hash") != (events[count-1]["entry_hash"] if count else None)
                    or payload.get("head_event_id") != (count if count else None)):
                    return {**result, "valid": False, "reason": "checkpoint identity, signature, or prefix mismatch"}
                result.update(anchored=True, anchored_event_count=count)
            except Exception:
                return {**result, "valid": False, "reason": "invalid checkpoint signature or trusted key required"}
        return result

    def checkpoint(self, private_pem: bytes | str) -> dict[str, Any]:
        report = self.verify()
        if not report["valid"]:
            raise ValueError("refusing to sign an invalid audit chain")
        return _sign({"version": VERSION, "namespace": self.namespace, "workspace": self.workspace,
                      **self._identity(), "event_count": report["event_count"], "head_event_id": report["head_event_id"],
                      "head_hash": report["head_hash"], "created_at": datetime.now(timezone.utc).isoformat()}, private_pem)
