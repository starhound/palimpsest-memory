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

from palimpsest.native_search_backends import WriteConflict
from palimpsest.opensearch_search_envelope import complete_search_execution
from palimpsest.security import (
    PROTECTED_CAPABILITIES,
    ROLES,
    AuthenticationError,
    CredentialRegistry,
    Principal,
    RoleError,
)

_SCHEMA = "palimpsest-credential-registry-v1"
_GRANT_FIELDS = frozenset({"capability", "namespace", "workspace", "created_at",
                           "expires_at", "revoked_at"})


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: Any) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("timezone-aware ISO 8601 timestamp required")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timezone-aware ISO 8601 timestamp required")
    return parsed.astimezone(timezone.utc)


def _now() -> str:
    return _utcnow().isoformat().replace("+00:00", "Z")


def _validate_expiry(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("expires_at must be timezone-aware ISO 8601 text or null")
    _parse_iso(value)
    return value


class CredentialRegistryUnavailable(RuntimeError):
    """Authentication could not establish a reliable registry result."""


class OpenSearchCredentialRegistry:
    """Store credential records in a dedicated, concrete OpenSearch index.

    V1 defaults to the first active match in document-ID and credential-list
    order. Opt in to reject_ambiguous_tokens only after reviewing existing
    digests: any repeated matching digest, even revoked, denies authentication.
    This instance-local read policy is not a migration or a write-side uniqueness
    guarantee. V1 provisioning can still create duplicates.
    """

    def __init__(self, backend: Any, namespace: str, workspace: str, *,
                 reject_ambiguous_tokens: bool = False, protected_review: bool = False):
        if type(reject_ambiguous_tokens) is not bool:
            raise TypeError("reject_ambiguous_tokens must be a bool")
        if type(protected_review) is not bool:
            raise TypeError("protected_review must be a bool")
        self._reject_ambiguous_tokens = reject_ambiguous_tokens
        self.protected_review = protected_review
        for value, name in ((namespace, "namespace"), (workspace, "workspace")):
            if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
                raise ValueError(f"invalid {name}")
        self.backend, self.namespace, self.workspace = backend, namespace, workspace
        self.scope = {"namespace": namespace, "workspace": workspace}
        self._pin = None
        self._pin_lock = Lock()

    def _mapping(self):
        properties = {
            "schema": {"type": "keyword"}, "namespace": {"type": "keyword"},
            "workspace": {"type": "keyword"}, "principal_id": {"type": "keyword"},
            "agent": {"type": "keyword"}, "deployment": {"type": "keyword"},
            "role": {"type": "keyword"}, "created_at": {"type": "date"},
            "revoked_at": {"type": "date"},
            "credentials": {"type": "object", "enabled": False},
        }
        if self.protected_review:
            # Opt-in protected capabilities are stored in the principal document
            # so grant/revocation and credential revocation share one CAS token.
            properties["protected_grants"] = {"type": "object", "enabled": False}
            # Monotonic durable decision fence written by the same CAS as grant
            # changes: a reviewer decision claim and a revocation serialize on
            # this document across processes.
            properties["protected_review_gate"] = {"type": "object", "enabled": False}
        return {"dynamic": "strict", "_meta": {"schema": _SCHEMA, **self.scope},
                "properties": properties}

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

    def _read(self, ident, *, realtime=False):
        doc_id = self._principal_doc_id(*ident)
        path = "/_doc/" + doc_id + ("?realtime=true" if realtime else "")
        doc = self.backend._request("GET", path, allow_not_found=True)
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
        if self.protected_review:
            if ("protected_grants" not in src or not self._valid_grants(src["protected_grants"])
                    or "protected_review_gate" not in src
                    or not self._valid_gate(src["protected_review_gate"])):
                raise RuntimeError("invalid scoped credential principal readback")
        if type(doc.get("_seq_no")) is not int or type(doc.get("_primary_term")) is not int:
            raise RuntimeError("credential CAS identity unavailable")
        return doc

    def _enumerate(self, *, authentication=False):
        self.verify()
        limit = 10000
        query = {"size": limit, "query": {"bool": {"filter": [
            {"term": {"namespace": self.namespace}}, {"term": {"workspace": self.workspace}}]}},
            "sort": [{"_id": "asc"}]}
        path = "/_search"
        if authentication:
            path += "?allow_partial_search_results=false"
            query.pop("sort")  # Completeness, not hit order, matters for authentication.
            query.update(track_total_hits=True, _source=[*self.scope, "agent", "deployment"])
        response = self.backend._request("POST", path, query)
        envelope = response.get("hits") if isinstance(response, dict) else None
        if not isinstance(envelope, dict):
            raise RuntimeError("invalid credential enumeration envelope")
        hits = envelope.get("hits")
        if not isinstance(hits, list) or len(hits) >= limit:
            raise RuntimeError("invalid or oversized scoped credential enumeration")
        if authentication:
            total = envelope.get("total")
            if (not complete_search_execution(response)
                    or not isinstance(total, dict) or total.get("relation") != "eq"
                    or type(total.get("value")) is not int or total["value"] != len(hits)):
                raise RuntimeError("incomplete credential enumeration")
        docs = []
        seen = set()
        for hit in hits:
            source = hit.get("_source") if isinstance(hit, dict) else None
            if not isinstance(source, dict):
                raise RuntimeError("invalid credential enumeration hit")
            ident = (source.get("agent"), source.get("deployment"))
            if (hit.get("_index") != self.backend.index or source.get("namespace") != self.namespace
                    or source.get("workspace") != self.workspace or not all(isinstance(x, str) for x in ident)
                    or hit.get("_id") != self._principal_doc_id(*ident)):
                raise RuntimeError("credential enumeration scope mismatch")
            if authentication and ident in seen:
                raise RuntimeError("duplicate credential enumeration hit")
            seen.add(ident)
            current = self._read(ident, realtime=authentication)
            if current is not None:
                docs.append(current)
            elif authentication:
                raise RuntimeError("missing credential principal during enumeration")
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

    def provision(self, agent, deployment, workspace, role="agent", token=None, *,
                  capability=None, expires_at=None):
        if role not in ROLES:
            raise ValueError("invalid role")
        if capability is not None:
            if not self.protected_review:
                raise ValueError("protected review is not enabled")
            if capability not in PROTECTED_CAPABILITIES or role != "agent":
                raise ValueError("invalid protected capability or role")
        expires_at = _validate_expiry(expires_at)
        if expires_at is not None and capability is None:
            raise ValueError("expires_at requires a protected capability")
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
        grants = []
        if self.protected_review:
            if capability is not None:
                grants.append({"capability": capability, "namespace": self.namespace,
                               "workspace": workspace, "created_at": now,
                               "expires_at": expires_at, "revoked_at": None})
        source = {"schema": _SCHEMA, **self.scope, "principal_id": principal_id, "agent": agent,
                  "deployment": deployment, "role": role, "created_at": now, "revoked_at": None,
                  "credentials": [{"id": credential_id, "token_hash": self._token_hash(token),
                                   "created_at": now, "rotated_at": None, "revoked_at": None}]}
        if self.protected_review:
            source["protected_grants"] = grants
            source["protected_review_gate"] = {"epoch": 0, "decision_id": None, "decided_at": None}
        self._write(ident, source)
        record = {"credential_id": credential_id, "principal_id": principal_id, "token": token,
                  "agent": agent, "deployment": deployment, "workspace": workspace, "role": role}
        if capability is not None:
            record["capability"] = capability
            record["expires_at"] = expires_at
        return record

    def provision_protected(self, agent, deployment, workspace, capability, token=None, *,
                            expires_at=None):
        """Provision one narrow proposal or project-review principal (opt-in)."""
        if capability not in PROTECTED_CAPABILITIES:
            raise ValueError("invalid protected capability")
        return self.provision(agent, deployment, workspace, role="agent", token=token,
                              capability=capability, expires_at=expires_at)

    def authenticate(self, token, workspace=None):
        if not isinstance(token, str) or not token:
            raise AuthenticationError("unauthorized")
        if workspace is not None and workspace != self.workspace:
            raise AuthenticationError("unauthorized")
        try:
            token_hash = self._token_hash(token)
        except UnicodeEncodeError:
            raise AuthenticationError("unauthorized") from None
        match = None
        matching_digests = 0
        try:
            docs = self._enumerate(authentication=True)
            for doc in sorted(docs, key=lambda doc: doc["_id"]):
                src = doc["_source"]
                if not self._valid_revocation(src) or not src["principal_id"]:
                    raise RuntimeError("invalid principal state")
                ids = set()
                for cred in src["credentials"]:
                    if not isinstance(cred, dict) or not self._valid_revocation(cred):
                        raise RuntimeError("invalid credential state")
                    ident, digest = cred.get("id"), cred.get("token_hash")
                    if (not isinstance(ident, str) or not ident or ident in ids
                            or not isinstance(digest, str) or len(digest) != 64
                            or any(c not in "0123456789abcdef" for c in digest)):
                        raise RuntimeError("invalid credential identity")
                    ids.add(ident)
                    if secrets.compare_digest(digest, token_hash):
                        matching_digests += 1
                        if match is None and src["revoked_at"] is None and cred["revoked_at"] is None:
                            match = src, cred
        except (RuntimeError, ValueError, TypeError, AttributeError):
            raise CredentialRegistryUnavailable("credential registry unavailable") from None
        if self._reject_ambiguous_tokens and matching_digests > 1:
            raise AuthenticationError("unauthorized")
        if match is not None:
            src, cred = match
            capabilities = (self._active_capabilities(src, self.workspace, self.namespace)
                            if self.protected_review else ())
            return Principal(src["principal_id"], src["agent"], src["deployment"],
                             self.workspace, src["role"], cred["id"], capabilities)
        raise AuthenticationError("unauthorized")

    @staticmethod
    def _valid_revocation(record):
        return "revoked_at" in record and (
            record["revoked_at"] is None or isinstance(record["revoked_at"], str))

    @staticmethod
    def _valid_grant(grant) -> bool:
        if not isinstance(grant, dict) or set(grant) != _GRANT_FIELDS:
            return False
        if grant.get("capability") not in PROTECTED_CAPABILITIES:
            return False
        for field in ("namespace", "workspace", "created_at"):
            value = grant.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
                return False
        for field in ("expires_at", "revoked_at"):
            value = grant.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                return False
            try:
                _parse_iso(value)
            except ValueError:
                return False
        return True

    def _valid_grants(self, grants) -> bool:
        return isinstance(grants, list) and all(self._valid_grant(grant) for grant in grants)

    @staticmethod
    def _valid_gate(gate) -> bool:
        if not isinstance(gate, dict) or set(gate) != {"epoch", "decision_id", "decided_at"}:
            return False
        if type(gate.get("epoch")) is not int or gate["epoch"] < 0:
            return False
        decision_id, decided_at = gate.get("decision_id"), gate.get("decided_at")
        if decision_id is None and decided_at is None:
            return gate["epoch"] == 0
        if not isinstance(decision_id, str) or not decision_id or len(decision_id) > 256 or "\x00" in decision_id:
            return False
        if not isinstance(decided_at, str) or not decided_at or len(decided_at) > 64:
            return False
        try:
            _parse_iso(decided_at)
        except ValueError:
            return False
        return True

    def _active_capabilities(self, src, workspace, namespace, now=None):
        now = _utcnow() if now is None else now
        capabilities = set()
        for grant in src.get("protected_grants", []):
            if (grant.get("namespace") != namespace or grant.get("workspace") != workspace
                    or grant.get("revoked_at") is not None):
                continue
            expires_at = grant.get("expires_at")
            if expires_at is not None and now >= _parse_iso(expires_at):
                continue
            capabilities.add(grant["capability"])
        return tuple(sorted(capabilities))

    def _find_principal(self, principal_id):
        found = [doc for doc in self._enumerate()
                 if doc["_source"].get("principal_id") == principal_id]
        if not found:
            return None
        if len(found) != 1:
            raise RuntimeError("ambiguous credential principal")
        return found[0]

    def _mutate_principal(self, principal_id, mutate):
        for _ in range(4):
            doc = self._find_principal(principal_id)
            if doc is None:
                raise ValueError("principal not found")
            source = doc["_source"]
            updated, result = mutate(source)
            ident = (source["agent"], source["deployment"])
            try:
                self._write(ident, updated, doc)
            except WriteConflict:
                continue
            return result
        raise RuntimeError("credential registry update contention")

    def grant_capability(self, principal_id, capability, *, namespace=None, workspace=None,
                         expires_at=None):
        if not self.protected_review:
            raise ValueError("protected review is not enabled")
        if capability not in PROTECTED_CAPABILITIES:
            raise ValueError("invalid protected review capability")
        if not isinstance(principal_id, str) or not principal_id:
            raise ValueError("principal id is required")
        namespace = self.namespace if namespace is None else namespace
        workspace = self.workspace if workspace is None else workspace
        for value, name in ((namespace, "namespace"), (workspace, "workspace")):
            if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
                raise ValueError(f"invalid {name}")
        expires_at = _validate_expiry(expires_at)

        def mutate(source):
            if source.get("revoked_at") is not None or source.get("role") != "agent":
                raise ValueError("protected capability requires an active agent principal")
            grants = [dict(grant) for grant in source.get("protected_grants", [])]
            for grant in grants:
                if (grant["capability"] != capability
                        and grant["namespace"] == namespace and grant["workspace"] == workspace
                        and grant["revoked_at"] is None):
                    raise ValueError("proposal and review capabilities require separate principals")
            now = _now()
            replacement = {"capability": capability, "namespace": namespace, "workspace": workspace,
                           "created_at": now, "expires_at": expires_at, "revoked_at": None}
            updated_grants = []
            replaced = False
            for grant in grants:
                if (grant["capability"] == capability and grant["namespace"] == namespace
                        and grant["workspace"] == workspace):
                    if not replaced:
                        updated_grants.append(replacement)
                        replaced = True
                    continue
                updated_grants.append(grant)
            if not replaced:
                updated_grants.append(replacement)
            return {**source, "protected_grants": updated_grants}, replacement

        return self._mutate_principal(principal_id, mutate)

    def revoke_capability(self, principal_id, capability, *, namespace=None, workspace=None):
        if not self.protected_review:
            raise ValueError("protected review is not enabled")
        if capability not in PROTECTED_CAPABILITIES:
            raise ValueError("invalid protected review capability")
        if not isinstance(principal_id, str) or not principal_id:
            raise ValueError("principal id is required")
        namespace = self.namespace if namespace is None else namespace
        workspace = self.workspace if workspace is None else workspace

        def mutate(source):
            grants = [dict(grant) for grant in source.get("protected_grants", [])]
            now = _now()
            for grant in grants:
                if (grant["capability"] == capability and grant["namespace"] == namespace
                        and grant["workspace"] == workspace and grant["revoked_at"] is None):
                    grant["revoked_at"] = now
                    return {**source, "protected_grants": grants}, {
                        "principal_id": principal_id, "namespace": namespace,
                        "workspace": workspace, "capability": capability, "revoked": True}
            raise ValueError("protected capability not found")

        return self._mutate_principal(principal_id, mutate)

    def require_live_protected_capability(self, principal, capability, *, now=None):
        """Re-read one live principal/credential/grant for a protected decision.

        Cached ``Principal.capabilities`` is only an early hint.  A revocation or
        expiry committed after that snapshot fails here before mutation.
        """
        from contracts.operations import RequestDenied

        if not self.protected_review:
            raise RequestDenied("protected review is not enabled")
        if capability not in PROTECTED_CAPABILITIES:
            raise RequestDenied("invalid protected capability")
        if principal is None:
            raise RequestDenied("protected capability required")
        cached = tuple(getattr(principal, "capabilities", ()) or ())
        if capability not in cached or any(item != capability for item in cached):
            raise RequestDenied("separate protected capability principals required")
        if capability == "proposal_review" and "proposal_submit" in cached:
            raise RequestDenied("separate proposal and review principals required")
        for field in ("principal_id", "credential_id", "agent", "deployment", "workspace"):
            if not isinstance(getattr(principal, field, None), str) or not getattr(principal, field):
                raise RequestDenied("protected capability required")
        if principal.workspace != self.workspace:
            raise RequestDenied("request scope not available")
        try:
            doc = self._read((principal.agent, principal.deployment), realtime=True)
        except (RuntimeError, ValueError, TypeError):
            raise RequestDenied("protected capability unavailable") from None
        if doc is None:
            raise RequestDenied("protected capability unavailable")
        source = doc["_source"]
        credential = next((item for item in source["credentials"]
                           if isinstance(item, dict) and item.get("id") == principal.credential_id),
                          None)
        if (source.get("principal_id") != principal.principal_id
                or source.get("agent") != principal.agent
                or source.get("deployment") != principal.deployment
                or source.get("role") != "agent" or source.get("revoked_at") is not None
                or credential is None or credential.get("revoked_at") is not None):
            raise RequestDenied("protected capability not available")
        live = self._active_capabilities(source, self.workspace, self.namespace, now=now)
        if capability not in live or any(item != capability for item in live):
            raise RequestDenied("protected capability revoked or expired")
        if capability == "proposal_review" and "proposal_submit" in live:
            raise RequestDenied("separate proposal and review principals required")
        return live

    def claim_protected_review_decision(self, principal, capability, *, decision_id, now=None):
        """Atomically claim one reviewer decision on the reviewer's own principal document.

        Reviewer grant revocation, credential revocation and credential rotation
        all CAS-update the same principal document.  This method validates the
        live grant and expires check, then writes a monotonically incremented
        ``protected_review_gate`` fence with the same document CAS.  A
        revocation that commits first is observed by the next attempt and
        denies; a claim that commits first is ordered before a later
        revocation.  The document write is confirmed by readback, so the
        decision fence is durable across processes; no process-local lock or
        second read is used as the serialization point.
        """
        from contracts.operations import RequestDenied

        if not self.protected_review:
            raise RequestDenied("protected review is not enabled")
        if capability not in PROTECTED_CAPABILITIES:
            raise RequestDenied("invalid protected capability")
        if not isinstance(decision_id, str) or not decision_id or len(decision_id) > 256 or "\x00" in decision_id:
            raise RequestDenied("invalid protected decision identity")
        if principal is None:
            raise RequestDenied("protected capability required")
        cached = tuple(getattr(principal, "capabilities", ()) or ())
        if capability not in cached or any(item != capability for item in cached):
            raise RequestDenied("separate protected capability principals required")
        for field in ("principal_id", "credential_id", "agent", "deployment", "workspace"):
            if not isinstance(getattr(principal, field, None), str) or not getattr(principal, field):
                raise RequestDenied("protected capability required")
        if principal.workspace != self.workspace:
            raise RequestDenied("request scope not available")
        ident = (principal.agent, principal.deployment)
        decided_at = _now() if now is None else now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        for _attempt in range(8):
            try:
                doc = self._read(ident, realtime=True)
            except (RuntimeError, ValueError, TypeError):
                raise RequestDenied("protected capability unavailable") from None
            if doc is None:
                raise RequestDenied("protected capability unavailable")
            source = doc["_source"]
            credential = next((item for item in source["credentials"]
                               if isinstance(item, dict) and item.get("id") == principal.credential_id),
                              None)
            if (source.get("principal_id") != principal.principal_id
                    or source.get("agent") != principal.agent
                    or source.get("deployment") != principal.deployment
                    or source.get("role") != "agent" or source.get("revoked_at") is not None
                    or credential is None or credential.get("revoked_at") is not None):
                raise RequestDenied("protected capability not available")
            live = self._active_capabilities(source, self.workspace, self.namespace, now=now)
            if capability not in live or any(item != capability for item in live):
                raise RequestDenied("protected capability revoked or expired")
            if capability == "proposal_review" and "proposal_submit" in live:
                raise RequestDenied("separate proposal and review principals required")
            gate = source.get("protected_review_gate")
            if not self._valid_gate(gate):
                raise RequestDenied("protected decision fence unavailable")
            updated_gate = {"epoch": gate["epoch"] + 1, "decision_id": decision_id,
                            "decided_at": decided_at}
            updated = {**source, "protected_review_gate": updated_gate}
            try:
                readback = self._write(ident, updated, doc)
            except WriteConflict:
                continue
            except (RuntimeError, ValueError, TypeError):
                raise RequestDenied("protected decision claim unavailable") from None
            return {"principal_id": principal.principal_id, "capability": capability,
                    "decision_id": decision_id, "epoch": updated_gate["epoch"],
                    "decided_at": decided_at, "seq_no": readback["_seq_no"],
                    "primary_term": readback["_primary_term"]}
        raise RequestDenied("protected decision claim contention; retry")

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

    def recovery_principals(self):
        """Read-only principal/credential inventory for explicit staged recovery.

        Raw tokens and token hashes never leave the registry. The caller uses
        this to validate principals and scopes before reissuing target-bound
        credentials; this method performs no write.
        """
        rows = []
        for doc in self._enumerate():
            source = doc["_source"]
            rows.append({"principal_id": source["principal_id"], "agent": source["agent"],
                         "deployment": source["deployment"], "workspace": self.workspace,
                         "role": source["role"],
                         "credentials": [{"id": credential["id"],
                                          "revoked_at": credential["revoked_at"]}
                                         for credential in source["credentials"]]})
        return rows
