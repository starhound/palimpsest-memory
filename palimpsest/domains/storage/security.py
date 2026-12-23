"""Server-owned credential and principal registry for multi-agent deployments."""
from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

ROLES = {"agent", "read-write", "admin"}
PROTECTED_CAPABILITIES = {"proposal_submit", "proposal_review", "proposal_receipt"}
PROTECTED_REVIEW_GRANTS_SQL = """CREATE TABLE IF NOT EXISTS protected_review_grants (
              principal_id TEXT NOT NULL REFERENCES principals(id),
              namespace TEXT NOT NULL, workspace TEXT NOT NULL,
              capability TEXT NOT NULL CHECK(capability IN ('proposal_submit','proposal_review','proposal_receipt')),
              created_at TEXT NOT NULL,
              PRIMARY KEY(principal_id, namespace, workspace, capability)
            )"""
PROTECTED_REVIEW_GRANTS_CANONICAL_SQL = PROTECTED_REVIEW_GRANTS_SQL.replace(
    "CREATE TABLE IF NOT EXISTS ", "CREATE TABLE ", 1)

@dataclass(frozen=True)
class Principal:
    principal_id: str
    agent: str
    deployment: str
    workspace: str
    role: str
    credential_id: str
    capabilities: tuple = ()

    def has_capability(self, capability):
        return capability in self.capabilities

class SecurityError(PermissionError):
    code = "forbidden"
class AuthenticationError(SecurityError):
    code = "unauthorized"
    status = 401
class RoleError(SecurityError):
    code = "forbidden"
    status = 403

class CredentialRegistry:
    """SQLite-backed registry; plaintext credentials are never stored or logged."""
    def __init__(self, store, *, protected_review=None):
        self.store = store
        if protected_review is None:
            protected_review = getattr(store, "_protected_review", False)
        self.protected_review = bool(protected_review)
        if not getattr(store, 'read_only', False):
            self.ensure_schema()

    def _require_protected(self):
        if not self.protected_review:
            raise ValueError("protected review is not enabled")

    def ensure_schema(self):
        with self.store._connection(write=True) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS principals (
              id TEXT PRIMARY KEY, agent TEXT NOT NULL, deployment TEXT NOT NULL,
              role TEXT NOT NULL CHECK(role IN ('agent','read-write','admin')),
              created_at TEXT NOT NULL, revoked_at TEXT,
              UNIQUE(agent, deployment)
            );
            CREATE TABLE IF NOT EXISTS principal_workspaces (
              principal_id TEXT NOT NULL REFERENCES principals(id), workspace TEXT NOT NULL,
              PRIMARY KEY(principal_id, workspace)
            );
            CREATE TABLE IF NOT EXISTS credentials (
              id TEXT PRIMARY KEY, principal_id TEXT NOT NULL REFERENCES principals(id),
              token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
              rotated_at TEXT, revoked_at TEXT
            );
            CREATE INDEX IF NOT EXISTS credentials_active ON credentials(token_hash, revoked_at);
            """)
            # Protected review is opt-in per Service.  Creating its grant
            # table must not change the legacy/0.19 startup schema evidence.
            if self.protected_review:
                db.execute(PROTECTED_REVIEW_GRANTS_SQL)

    def grant_capability(self, principal_id, capability, namespace=None, workspace=None):
        self._require_protected()
        if capability not in PROTECTED_CAPABILITIES:
            raise ValueError("invalid protected review capability")
        namespace = self.store.namespace if namespace is None else namespace
        workspace = self.store.workspace if workspace is None else workspace
        with self.store._connection(write=True) as db:
            row = db.execute(
                "SELECT role,revoked_at FROM principals WHERE id=?", (principal_id,)
            ).fetchone()
            if row is None or row["revoked_at"] is not None or row["role"] != "agent":
                raise ValueError("protected capability requires an active agent principal")
            existing = [r[0] for r in db.execute(
                "SELECT capability FROM protected_review_grants WHERE principal_id=?",
                (principal_id,)).fetchall()]
            if existing and capability not in existing:
                raise ValueError("proposal and review capabilities require separate principals")
            db.execute(
                "INSERT OR IGNORE INTO protected_review_grants VALUES(?,?,?,?,?)",
                (principal_id, namespace, workspace, capability, self._now()),
            )
        return {"principal_id": principal_id, "namespace": namespace,
                "workspace": workspace, "capability": capability}

    def revoke_capability(self, principal_id, capability, namespace=None, workspace=None):
        self._require_protected()
        if capability not in PROTECTED_CAPABILITIES:
            raise ValueError("invalid protected review capability")
        namespace = self.store.namespace if namespace is None else namespace
        workspace = self.store.workspace if workspace is None else workspace
        with self.store._connection(write=True) as db:
            cur = db.execute(
                "DELETE FROM protected_review_grants WHERE principal_id=? AND namespace=? "
                "AND workspace=? AND capability=?",
                (principal_id, namespace, workspace, capability),
            )
            if not cur.rowcount:
                raise ValueError("protected capability not found")
        return {"principal_id": principal_id, "namespace": namespace,
                "workspace": workspace, "capability": capability, "revoked": True}

    @staticmethod
    def _hash(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()
    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def provision(self, agent, deployment, workspace, role="agent", token=None, capability=None):
        if role not in ROLES: raise ValueError("invalid role")
        if capability is not None and (capability not in PROTECTED_CAPABILITIES or role != "agent"):
            raise ValueError("invalid protected capability or role")
        if capability is not None:
            self._require_protected()
        for value in (agent, deployment, workspace):
            if not isinstance(value, str) or not value.strip(): raise ValueError("identity values must be non-empty")
        token = token or secrets.token_urlsafe(32)
        principal_id, credential_id, now = str(uuid.uuid4()), str(uuid.uuid4()), self._now()
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO principals VALUES(?,?,?,?,?,NULL)", (principal_id,agent,deployment,role,now))
            db.execute("INSERT INTO principal_workspaces VALUES(?,?)", (principal_id,workspace))
            db.execute("INSERT INTO credentials VALUES(?,?,?,?,NULL,NULL)", (credential_id,principal_id,self._hash(token),now))
            if capability is not None:
                db.execute("INSERT INTO protected_review_grants VALUES(?,?,?,?,?)",
                           (principal_id, self.store.namespace, workspace, capability, now))
        result = {"credential_id": credential_id, "principal_id": principal_id, "token": token,
                  "agent": agent, "deployment": deployment, "workspace": workspace, "role": role}
        if capability is not None:
            result["capability"] = capability
        return result

    def provision_protected(self, agent, deployment, workspace, capability, token=None):
        """Provision a narrowly scoped proposal or project-review principal."""
        return self.provision(agent, deployment, workspace, role="agent",
                              token=token, capability=capability)

    def authenticate(self, token, workspace=None):
        if not isinstance(token, str) or not token: raise AuthenticationError("unauthorized")
        with self.store._connection() as db:
            row = db.execute("""SELECT c.id credential_id,p.id principal_id,p.agent,p.deployment,p.role,pw.workspace
              FROM credentials c JOIN principals p ON p.id=c.principal_id
              JOIN principal_workspaces pw ON pw.principal_id=p.id
              WHERE c.token_hash=? AND c.revoked_at IS NULL AND p.revoked_at IS NULL""", (self._hash(token),)).fetchone()
            if row is None or (workspace is not None and row["workspace"] != workspace):
                raise AuthenticationError("unauthorized")
            try:
                capabilities = tuple(r[0] for r in db.execute(
                    "SELECT capability FROM protected_review_grants WHERE principal_id=? "
                    "AND namespace=? AND workspace=? ORDER BY capability",
                    (row["principal_id"], self.store.namespace, row["workspace"]),
                ).fetchall())
            except Exception:
                capabilities = ()
        return Principal(row["principal_id"],row["agent"],row["deployment"],row["workspace"],row["role"],row["credential_id"],capabilities)

    def rotate(self, credential_id, *, actor):
        self.require(actor, "admin")
        token, now, new_id = secrets.token_urlsafe(32), self._now(), str(uuid.uuid4())
        with self.store._connection(write=True) as db:
            row=db.execute("SELECT principal_id FROM credentials WHERE id=? AND revoked_at IS NULL",(credential_id,)).fetchone()
            if row is None: raise ValueError("credential not found")
            db.execute("UPDATE credentials SET rotated_at=?,revoked_at=? WHERE id=?",(now,now,credential_id))
            db.execute("INSERT INTO credentials VALUES(?,?,?,?,NULL,NULL)",(new_id,row["principal_id"],self._hash(token),now))
        return {"credential_id":new_id,"token":token}

    def revoke(self, credential_id, *, actor):
        self.require(actor, "admin")
        with self.store._connection(write=True) as db:
            cur=db.execute("UPDATE credentials SET revoked_at=? WHERE id=? AND revoked_at IS NULL",(self._now(),credential_id))
            if not cur.rowcount: raise ValueError("credential not found")
        return {"credential_id":credential_id,"revoked":True}

    @staticmethod
    def require(principal, role, workspace=None):
        if principal is None: raise AuthenticationError("unauthorized")
        ranks={"agent":0,"read-write":1,"admin":2}
        if ranks.get(principal.role,-1) < ranks[role]: raise RoleError("insufficient role")
        if workspace is not None and principal.workspace != workspace: raise RoleError("workspace not permitted")
        return principal

    def authorize(self, principal, operation, workspace=None):
        spec = {"read": {"agent","read-write","admin"}, "write": {"read-write","admin"}, "admin": {"admin"}, "diagnostic": {"admin"}}[operation]
        if principal is None or principal.role not in spec: raise RoleError("insufficient role")
        return self.require(principal, principal.role, workspace)


def require_live_protected_capability(db, store, principal, capability):
    """Re-read the live grant inside the caller's serialized write transaction.

    Cached ``Principal.capabilities`` is only an early hint.  Revocation or
    credential revocation committed after that snapshot must win before any
    proposal lookup or mutation.
    """
    from contracts.operations import RequestDenied

    if (principal is None or not hasattr(principal, "principal_id")
            or not hasattr(principal, "credential_id")):
        raise RequestDenied("protected capability required")
    cached = tuple(getattr(principal, "capabilities", ()) or ())
    if capability not in cached or any(item != capability for item in cached):
        raise RequestDenied("separate protected capability principals required")
    if capability == "proposal_review" and "proposal_submit" in cached:
        raise RequestDenied("separate proposal and review principals required")
    if principal.workspace != store.workspace:
        raise RequestDenied("request scope not available")
    row = db.execute(
        """SELECT p.id principal_id, p.agent, p.deployment, p.role,
                  p.revoked_at principal_revoked, c.id credential_id,
                  c.revoked_at credential_revoked
           FROM principals p
           JOIN credentials c ON c.principal_id = p.id
           JOIN principal_workspaces pw ON pw.principal_id = p.id
           WHERE p.id=? AND c.id=? AND pw.workspace=?""",
        (principal.principal_id, principal.credential_id, store.workspace),
    ).fetchone()
    if (row is None or row["principal_revoked"] is not None
            or row["credential_revoked"] is not None or row["role"] != "agent"
            or (row["agent"], row["deployment"])
            != (principal.agent, principal.deployment)):
        raise RequestDenied("protected capability not available")
    live = tuple(r[0] for r in db.execute(
        """SELECT capability FROM protected_review_grants
           WHERE principal_id=? AND namespace=? AND workspace=?
           ORDER BY capability""",
        (principal.principal_id, store.namespace, store.workspace),
    ).fetchall())
    if capability not in live or any(item != capability for item in live):
        raise RequestDenied("protected capability revoked or incompatible with this principal")
    if capability == "proposal_review" and "proposal_submit" in live:
        raise RequestDenied("separate proposal and review principals required")
    return live
