"""Scoped OpenSearch credential registry parity primitives.

Each principal and its credential lifecycle are one CAS-updated document. Raw
bearer tokens are returned once in receipts and only SHA-256 hashes persist.
This module is intentionally not wired into Service or a transport.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timezone
from threading import Lock
from typing import Any

from .native_search_backends import WriteConflict
from .security import (
    ROLES,
    AuthenticationError,
    CredentialRegistry,
    Principal,
    RoleError,
)

_SCHEMA = "palimpsest-credential-registry-v1"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class OpenSearchCredentialRegistry:
    """Store credential records in a dedicated, concrete OpenSearch index."""

    def __init__(self, backend: Any, namespace: str, workspace: str):
        for value, name in ((namespace, "namespace"), (workspace, "workspace")):
            if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
                raise ValueError(f"invalid {name}")
        self.backend, self.namespace, self.workspace = backend, namespace, workspace
        self.scope = {"namespace": namespace, "workspace": workspace}
        self._pin = None
        self._pin_lock = Lock()

    def _mapping(self):
        return {"dynamic": "strict", "_meta": {"schema": _SCHEMA, **self.scope}, "properties": {
            "schema": {"type": "keyword"}, "namespace": {"type": "keyword"},
            "workspace": {"type": "keyword"}, "principal_id": {"type": "keyword"},
            "agent": {"type": "keyword"}, "deployment": {"type": "keyword"},
            "role": {"type": "keyword"}, "created_at": {"type": "date"},
            "revoked_at": {"type": "date"},
            "credentials": {"type": "object", "enabled": False},
        }}

    def initialize(self) -> None:
        existing = self.backend._request("GET", "", allow_not_found=True)
        if isinstance(existing, dict) and existing.get("status") == 404:
            reply = self.backend._request("PUT", "", {
                "settings": {"index": {"knn": True, "knn.derived_source.enabled": False}},
                "mappings": self._mapping(),
            }, allow_already_exists=True)
            error = reply.get("error", {}) if isinstance(reply, dict) else {}
            concurrent = isinstance(error, dict) and error.get("type") == "resource_already_exists_exception"
            if not concurrent and (not isinstance(reply, dict) or reply.get("acknowledged") is not True):
                raise RuntimeError("OpenSearch did not acknowledge credential index creation")
        else:
            self._check_index(existing)
        self.verify()

    def _check_index(self, result):
        if not isinstance(result, dict) or set(result) != {self.backend.index}:
            raise ValueError("credential registry requires its configured concrete index")
        index = result[self.backend.index]
        settings = index.get("settings", {}).get("index", {})
        derived = settings.get("knn.derived_source.enabled", settings.get("knn.derived_source", {}).get("enabled"))
        if (index.get("aliases") != {} or index.get("mappings") != self._mapping()
                or settings.get("knn") not in (True, "true") or derived not in (False, "false")):
            raise ValueError("credential registry schema, scope or settings do not match")
        uid = settings.get("uuid")
        if not isinstance(uid, str) or not uid:
            raise ValueError("credential index identity unavailable")
        return uid

    def verify(self):
        index_uuid = self._check_index(self.backend._request("GET", ""))
        root = self.backend._request("GET", "/", root=True)
        cluster_uuid = root.get("cluster_uuid") if isinstance(root, dict) else None
        if (not isinstance(cluster_uuid, str) or not cluster_uuid or cluster_uuid == "_na_"
                or root.get("version", {}).get("distribution") != "opensearch"):
            raise ValueError("unverified OpenSearch credential registry cluster")
        identity = (cluster_uuid, index_uuid)
        with self._pin_lock:
            if self._pin is None:
                self._pin = identity
            elif self._pin != identity:
                raise RuntimeError("OpenSearch credential registry index or cluster changed")

    def _principal_doc_id(self, agent, deployment):
        return _sha([self.namespace, self.workspace, agent, deployment])

    def _read(self, ident):
        doc_id = self._principal_doc_id(*ident)
        doc = self.backend._request("GET", "/_doc/" + doc_id, allow_not_found=True)
        if isinstance(doc, dict) and doc.get("found") is False:
            if doc.get("_id") != doc_id or doc.get("_index") != self.backend.index:
                raise RuntimeError("invalid credential registry absence readback")
            return None
        src = doc.get("_source") if isinstance(doc, dict) else None
        if (not isinstance(src, dict) or doc.get("found") is not True or doc.get("_index") != self.backend.index
                or doc.get("_id") != doc_id or src.get("schema") != _SCHEMA
                or any(src.get(key) != value for key, value in self.scope.items())
                or src.get("agent") != ident[0] or src.get("deployment") != ident[1]
                or not isinstance(src.get("principal_id"), str) or src.get("role") not in ROLES
                or not isinstance(src.get("credentials"), list)):
            raise RuntimeError("invalid scoped credential principal readback")
        if type(doc.get("_seq_no")) is not int or type(doc.get("_primary_term")) is not int:
            raise RuntimeError("credential CAS identity unavailable")
        return doc

    def _enumerate(self):
        self.verify()
        query = {"size": 10000, "query": {"bool": {"filter": [
            {"term": {"namespace": self.namespace}}, {"term": {"workspace": self.workspace}}]}},
            "sort": [{"_id": "asc"}]}
        response = self.backend._request("POST", "/_search", query)
        hits = response.get("hits", {}).get("hits") if isinstance(response, dict) else None
        if not isinstance(hits, list):
            raise RuntimeError("invalid scoped credential enumeration")
        docs = []
        for hit in hits:
            source = hit.get("_source", {})
            ident = (source.get("agent"), source.get("deployment"))
            if (hit.get("_index") != self.backend.index or source.get("namespace") != self.namespace
                    or source.get("workspace") != self.workspace or not all(isinstance(x, str) for x in ident)
                    or hit.get("_id") != self._principal_doc_id(*ident)):
                raise RuntimeError("credential enumeration scope mismatch")
            current = self._read(ident)
            if current is not None:
                docs.append(current)
        if len(hits) == 10000:
            raise RuntimeError("credential enumeration exceeded bounded result size")
        self.verify()
        return docs

    def _write(self, ident, source, previous=None):
        self.verify()
        doc_id = self._principal_doc_id(*ident)
        if previous is None:
            path = f"/_create/{doc_id}?refresh=wait_for&wait_for_active_shards=all"
            expected = ("created",)
        else:
            path = (f"/_doc/{doc_id}?refresh=wait_for&wait_for_active_shards=all"
                    f"&if_seq_no={previous['_seq_no']}&if_primary_term={previous['_primary_term']}")
            expected = ("updated",)
        try:
            ack = self.backend._request("PUT", path, source, allow_conflict=True)
        except WriteConflict:
            raise
        self.backend._lifecycle_ack(ack, doc_id, expected)
        self.verify()
        readback = self._read(ident)
        if readback is None or readback["_source"] != source or any(readback[k] != ack[k] for k in ("_seq_no", "_primary_term")):
            raise RuntimeError("credential registry write could not be confirmed")
        return readback

    @staticmethod
    def _token_hash(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def provision(self, agent, deployment, workspace, role="agent", token=None):
        if role not in ROLES:
            raise ValueError("invalid role")
        for value in (agent, deployment, workspace):
            if not isinstance(value, str) or not value.strip() or "\x00" in value:
                raise ValueError("identity values must be non-empty")
        if workspace != self.workspace:
            raise RoleError("workspace not permitted")
        token = token or secrets.token_urlsafe(32)
        if not isinstance(token, str) or not token:
            raise ValueError("invalid token")
        now, principal_id, credential_id = _now(), str(uuid.uuid4()), str(uuid.uuid4())
        ident = (agent, deployment)
        source = {"schema": _SCHEMA, **self.scope, "principal_id": principal_id, "agent": agent,
                  "deployment": deployment, "role": role, "created_at": now, "revoked_at": None,
                  "credentials": [{"id": credential_id, "token_hash": self._token_hash(token),
                                   "created_at": now, "rotated_at": None, "revoked_at": None}]}
        self._write(ident, source)
        return {"credential_id": credential_id, "principal_id": principal_id, "token": token,
                "agent": agent, "deployment": deployment, "workspace": workspace, "role": role}

    def authenticate(self, token, workspace=None):
        if not isinstance(token, str) or not token:
            raise AuthenticationError("unauthorized")
        if workspace is not None and workspace != self.workspace:
            raise AuthenticationError("unauthorized")
        token_hash = self._token_hash(token)
        for doc in self._enumerate():
            src = doc["_source"]
            if src["revoked_at"] is not None:
                continue
            for cred in src["credentials"]:
                if (cred.get("token_hash") == token_hash and cred.get("revoked_at") is None):
                    return Principal(src["principal_id"], src["agent"], src["deployment"],
                                     self.workspace, src["role"], cred["id"])
        raise AuthenticationError("unauthorized")

    @staticmethod
    def require(principal, role, workspace=None):
        return CredentialRegistry.require(principal, role, workspace)

    def _admin(self, actor):
        self.require(actor, "admin", self.workspace)

    def _find_credential(self, credential_id):
        for doc in self._enumerate():
            for cred in doc["_source"]["credentials"]:
                if cred.get("id") == credential_id:
                    return doc
        return None

    def rotate(self, credential_id, *, actor):
        self._admin(actor)
        doc = self._find_credential(credential_id)
        if doc is None:
            raise ValueError("credential not found")
        source = doc["_source"]
        index = next((i for i, cred in enumerate(source["credentials"])
                      if cred["id"] == credential_id and cred["revoked_at"] is None), None)
        if index is None or source["revoked_at"] is not None:
            raise ValueError("credential not found")
        token, now, new_id = secrets.token_urlsafe(32), _now(), str(uuid.uuid4())
        old = dict(source["credentials"][index])
        old.update(rotated_at=now, revoked_at=now)
        new = {"id": new_id, "token_hash": self._token_hash(token), "created_at": now,
               "rotated_at": None, "revoked_at": None}
        updated = {**source, "credentials": [*source["credentials"][:index], old, new,
                                               *source["credentials"][index + 1:]]}
        try:
            self._write((source["agent"], source["deployment"]), updated, doc)
        except WriteConflict as exc:
            raise ValueError("credential not found") from exc
        return {"credential_id": new_id, "token": token}

    def revoke(self, credential_id, *, actor):
        self._admin(actor)
        doc = self._find_credential(credential_id)
        if doc is None:
            raise ValueError("credential not found")
        source = doc["_source"]
        index = next((i for i, cred in enumerate(source["credentials"])
                      if cred["id"] == credential_id and cred["revoked_at"] is None), None)
        if index is None:
            raise ValueError("credential not found")
        now = _now()
        credentials = list(source["credentials"])
        credentials[index] = {**credentials[index], "revoked_at": now}
        try:
            self._write((source["agent"], source["deployment"]), {**source, "credentials": credentials}, doc)
        except WriteConflict as exc:
            raise ValueError("credential not found") from exc
        return {"credential_id": credential_id, "revoked": True}

    def list(self, *, actor):
        self._admin(actor)
        rows = []
        for doc in self._enumerate():
            source = doc["_source"]
            for credential in source["credentials"]:
                rows.append({"credential_id": credential["id"], "principal_id": source["principal_id"],
                             "agent": source["agent"], "deployment": source["deployment"],
                             "role": source["role"], "revoked_at": credential["revoked_at"],
                             "rotated_at": credential["rotated_at"], "created_at": credential["created_at"]})
        rows.sort(key=lambda row: (row["created_at"], row["credential_id"]), reverse=True)
        return {"results": rows}
