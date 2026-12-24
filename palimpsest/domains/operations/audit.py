"""Scoped SHA-256 audit chains and externally retained Ed25519 checkpoints."""
import base64
from datetime import datetime, timezone
import hashlib
import json

VERSION = "audit-chain-v1"
FIELDS = ("id", "namespace", "workspace", "request_id", "principal", "operation",
          "resource", "outcome", "created_at", "details_json")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def event_hash(event):
    return hashlib.sha256(b"palimpsest-audit-event-v1\0" +
                          canonical({key: event[key] for key in FIELDS})).hexdigest()


def link_hash(sequence, previous, digest):
    return hashlib.sha256(b"palimpsest-audit-link-v1\0" + canonical({
        "sequence": sequence, "previous": previous, "event_hash": digest,
    })).hexdigest()


def append(db, event):
    head = db.execute("""SELECT sequence,entry_hash FROM audit_chain
        WHERE namespace=? AND workspace=? ORDER BY sequence DESC LIMIT 1""",
        (event["namespace"], event["workspace"])).fetchone()
    sequence = head["sequence"] + 1 if head else 1
    previous = head["entry_hash"] if head else None
    digest = event_hash(event)
    entry = link_hash(sequence, previous, digest)
    db.execute("""INSERT INTO audit_chain
        (event_id,namespace,workspace,sequence,previous_hash,event_hash,entry_hash)
        VALUES(?,?,?,?,?,?,?)""", (event["id"], event["namespace"], event["workspace"],
                                 sequence, previous, digest, entry))
    return {"sequence": sequence, "entry_hash": entry, "previous_hash": previous}


def initialize(store):
    """Seal pre-existing events once; never silently repair a damaged chain."""
    with store._connection(write=True) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(audit_events)")}
        if "details_json" not in columns:
            db.execute("ALTER TABLE audit_events ADD COLUMN details_json TEXT NOT NULL DEFAULT '{}'")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS audit_chain (
                event_id INTEGER PRIMARY KEY, namespace TEXT NOT NULL,
                workspace TEXT NOT NULL, sequence INTEGER NOT NULL,
                previous_hash TEXT, event_hash TEXT NOT NULL, entry_hash TEXT NOT NULL,
                UNIQUE(namespace,workspace,sequence)
            );
            CREATE TRIGGER IF NOT EXISTS audit_chain_no_update BEFORE UPDATE ON audit_chain
                BEGIN SELECT RAISE(ABORT, 'audit chain is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS audit_chain_no_delete BEFORE DELETE ON audit_chain
                BEGIN SELECT RAISE(ABORT, 'audit chain is append-only'); END;
        """)
        if db.execute("SELECT 1 FROM schema_meta WHERE key='audit_chain_version'").fetchone():
            return
        events = db.execute("SELECT * FROM audit_events ORDER BY id").fetchall()
        for event in events:
            append(db, event)
        db.execute("INSERT INTO schema_meta(key,value) VALUES('audit_chain_version',?)", (VERSION,))
        db.execute("INSERT INTO schema_meta(key,value) VALUES('audit_chain_legacy_max_id',?)",
                   (str(events[-1]["id"] if events else 0),))


def _crypto():
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    except ImportError as exc:
        raise RuntimeError("signed checkpoints require the audit extra: pip install '.[audit]'") from exc
    return serialization, Ed25519PrivateKey, Ed25519PublicKey


def key_id(public_key):
    serialization, _, _ = _crypto()
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()


def sign(payload, private_pem):
    serialization, private_type, _ = _crypto()
    private = serialization.load_pem_private_key(private_pem, password=None)
    if not isinstance(private, private_type):
        raise ValueError("checkpoint key must be Ed25519")
    payload = dict(payload, algorithm="Ed25519", key_id=key_id(private.public_key()))
    signature = private.sign(b"palimpsest-audit-checkpoint-v1\0" + canonical(payload))
    return {"payload": payload, "signature": base64.b64encode(signature).decode("ascii")}


def verify_signature(checkpoint, public_pem):
    """Require an independently trusted public key; never trust a bundled key."""
    serialization, _, public_type = _crypto()
    try:
        public = serialization.load_pem_public_key(public_pem)
        if not isinstance(public, public_type):
            return False
        payload = checkpoint["payload"]
        if payload["algorithm"] != "Ed25519" or payload["key_id"] != key_id(public):
            return False
        signature = base64.b64decode(checkpoint["signature"], validate=True)
        public.verify(signature, b"palimpsest-audit-checkpoint-v1\0" + canonical(payload))
        return True
    except Exception:
        return False


def verify(store, checkpoint=None, public_key=None):
    with store._connection() as db:
        # A read transaction keeps events and links at the same SQLite snapshot.
        if not db.in_transaction:
            db.execute("BEGIN")
        events = db.execute("SELECT * FROM audit_events WHERE namespace=? AND workspace=? ORDER BY id",
                            (store.namespace, store.workspace)).fetchall()
        links = db.execute("SELECT * FROM audit_chain WHERE namespace=? AND workspace=? ORDER BY sequence",
                           (store.namespace, store.workspace)).fetchall()
        database_id = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
        legacy_id = int(db.execute("SELECT value FROM schema_meta WHERE key='audit_chain_legacy_max_id'").fetchone()[0])
        result = {"version": VERSION, "database_id": database_id,
                  "scope": {"namespace": store.namespace, "workspace": store.workspace},
                  "valid": True, "anchored": False, "event_count": len(events),
                  "head_event_id": events[-1]["id"] if events else None,
                  "head_hash": links[-1]["entry_hash"] if links else None,
                  "legacy_event_count": sum(event["id"] <= legacy_id for event in events)}
        if len(events) != len(links):
            return dict(result, valid=False, reason="event/link count mismatch")
        previous = None
        for sequence, (event, link) in enumerate(zip(events, links), 1):
            digest = event_hash(event)
            expected = link_hash(sequence, previous, digest)
            if (link["event_id"] != event["id"] or link["sequence"] != sequence or
                    link["previous_hash"] != previous or link["event_hash"] != digest or
                    link["entry_hash"] != expected):
                return dict(result, valid=False, reason="audit chain mismatch", event_id=event["id"])
            previous = expected
        if checkpoint is not None:
            if not public_key:
                return dict(result, valid=False, reason="trusted public key required")
            pem = public_key.encode() if isinstance(public_key, str) else public_key
            if not verify_signature(checkpoint, pem):
                return dict(result, valid=False, reason="invalid checkpoint signature")
            payload = checkpoint["payload"]
            if any(payload.get(k) != v for k, v in {
                "version": VERSION, "database_id": database_id,
                "namespace": store.namespace, "workspace": store.workspace,
            }.items()):
                return dict(result, valid=False, reason="checkpoint identity/scope mismatch")
            count = payload.get("event_count")
            if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= len(links):
                return dict(result, valid=False, reason="checkpoint prefix missing")
            anchor = links[count - 1] if count else None
            if (payload.get("head_hash") != (anchor["entry_hash"] if anchor else None) or
                    payload.get("head_event_id") != (anchor["event_id"] if anchor else None)):
                return dict(result, valid=False, reason="checkpoint prefix mismatch")
            result["anchored"] = True
            result["anchored_event_count"] = count
        return result


def checkpoint(store, private_pem):
    report = verify(store)
    if not report["valid"]:
        raise ValueError("refusing to sign an invalid audit chain")
    return sign({"version": VERSION, "database_id": report["database_id"],
                 "namespace": store.namespace, "workspace": store.workspace,
                 "event_count": report["event_count"], "head_event_id": report["head_event_id"],
                 "head_hash": report["head_hash"],
                 "created_at": datetime.now(timezone.utc).isoformat()}, private_pem)
