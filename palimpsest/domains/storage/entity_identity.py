"""Explicit scoped canonical entity links, never inferred from equal labels."""
import hashlib
import hmac
import json
import sqlite3
import uuid

from .schema import validate as validate_core

VERSION = "entity-identity-v1"
MAX_MENTIONS = 16
MAX_CONTENT_BYTES = 16384

LINKS = "research_schema_entity_identity_links"
REVOCATIONS = "research_schema_entity_identity_revocations"
CHECKPOINTS = "research_schema_entity_identity_checkpoints"

LINKS_SQL = f'''CREATE TABLE {LINKS} (
    link_id TEXT PRIMARY KEY,
    canonical_entity_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    workspace TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    review_hash TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(namespace,workspace,memory_id,entity_name)
)'''
REVOCATIONS_SQL = f'''CREATE TABLE {REVOCATIONS} (
    event_id TEXT PRIMARY KEY,
    link_id TEXT NOT NULL UNIQUE,
    canonical_entity_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    workspace TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL
)'''
CHECKPOINTS_SQL = f'''CREATE TABLE {CHECKPOINTS} (
    migration_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    reader_version INTEGER NOT NULL,
    writer_version INTEGER NOT NULL,
    database_id TEXT NOT NULL,
    schema_sha256 TEXT NOT NULL
)'''

SCHEMA_OBJECTS = {
    LINKS: ("table", LINKS, LINKS_SQL),
    REVOCATIONS: ("table", REVOCATIONS, REVOCATIONS_SQL),
    CHECKPOINTS: ("table", CHECKPOINTS, CHECKPOINTS_SQL),
}
for table in (LINKS, REVOCATIONS, CHECKPOINTS):
    for action in ("UPDATE", "DELETE"):
        trigger = f"{table}_{action.lower()}_refuse"
        SCHEMA_OBJECTS[trigger] = (
            "trigger", table,
            f"CREATE TRIGGER {trigger} BEFORE {action} ON {table} BEGIN "
            f"SELECT RAISE(ABORT, 'entity identity records are immutable'); END",
        )
    trigger = f"{table}_no_replace"
    key = "migration_id" if table == CHECKPOINTS else (
        "link_id" if table == LINKS else "event_id")
    SCHEMA_OBJECTS[trigger] = (
        "trigger", table,
        f"CREATE TRIGGER {trigger} BEFORE INSERT ON {table} WHEN EXISTS "
        f"(SELECT 1 FROM {table} WHERE {key}=NEW.{key}) BEGIN "
        f"SELECT RAISE(ABORT, 'entity identity records are immutable'); END",
    )


def _normal(sql):
    return " ".join(sql.split())


SCHEMA_SHA256 = hashlib.sha256(json.dumps(
    [[kind, name, table, _normal(sql)]
     for name, (kind, table, sql) in sorted(SCHEMA_OBJECTS.items())],
    separators=(",", ":"), ensure_ascii=True,
).encode()).hexdigest()


class EntityIdentityError(ValueError):
    """Fixed error text for missing, stale, or incompatible identity evidence."""


def _refuse():
    raise EntityIdentityError("entity identity evidence unavailable or stale")


def validate_schema(db, database_id=None, *, create=False):
    names = set(SCHEMA_OBJECTS)
    found = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE sql IS NOT NULL") if row[0] in names}
    if not found:
        if not create:
            return False
        if not db.in_transaction:
            _refuse()
        for _, (_, _, sql) in SCHEMA_OBJECTS.items():
            db.execute(sql)
        result = database_id or validate_core(db)["database_id"]
        db.execute(f"INSERT INTO {CHECKPOINTS} VALUES(?,?,?,?,?,?)",
                   (VERSION, "complete", 1, 1, result, SCHEMA_SHA256))
        return True
    if not db.in_transaction:
        _refuse()
    if found != names:
        _refuse()
    rows = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master "
                       "WHERE sql IS NOT NULL ORDER BY name").fetchall()
    actual = {row[1]: (row[0], row[2], _normal(row[3])) for row in rows
              if row[1] in names}
    expected = {name: (kind, table, _normal(sql))
                for name, (kind, table, sql) in SCHEMA_OBJECTS.items()}
    if actual != expected:
        _refuse()
    identity = database_id or validate_core(db)["database_id"]
    checkpoint = [tuple(row) for row in db.execute(
        f"SELECT migration_id,state,reader_version,writer_version,database_id,schema_sha256 "
        f"FROM {CHECKPOINTS}")]
    if checkpoint != [(VERSION, "complete", 1, 1, identity, SCHEMA_SHA256)]:
        _refuse()
    return True


def _mentions(value):
    if not isinstance(value, list) or not 2 <= len(value) <= MAX_MENTIONS:
        raise ValueError("mentions must contain 2..16 exact source mentions")
    clean = []
    for mention in value:
        if not isinstance(mention, dict) or set(mention) != {"memory_id", "entity_name"}:
            raise ValueError("each mention requires memory_id and entity_name")
        memory_id, entity_name = mention["memory_id"], mention["entity_name"]
        if (not isinstance(memory_id, str) or not memory_id.strip() or len(memory_id.encode()) > 256
                or not isinstance(entity_name, str) or not entity_name.strip()
                or len(entity_name.encode()) > 256):
            raise ValueError("mention values must be nonempty strings of at most 256 bytes")
        clean.append({"memory_id": memory_id, "entity_name": entity_name})
    clean.sort(key=lambda item: (item["memory_id"], item["entity_name"]))
    keys = [(item["memory_id"], item["entity_name"]) for item in clean]
    if len(keys) != len(set(keys)):
        raise ValueError("mentions must be unique")
    return clean


def _actor(principal):
    if principal is None:
        return ["local"]
    return [getattr(principal, name, None) for name in ("agent", "deployment", "workspace")]


def _snapshot(store, db, mentions, canonical_entity_id, principal):
    from palimpsest.retrieval import support_decision
    from palimpsest.domains.retrieval.freshness import FreshnessPolicy

    now = store._now(db)
    if not FreshnessPolicy._timestamp(now):
        _refuse()
    effective = FreshnessPolicy._timestamp(now).isoformat()
    state = store._candidate_state_sql()
    temporal = store._temporal_eligibility_sql()
    policy_sql = " AND ".join(expression for _, expression in
                              store._candidate_policy_stages(state, temporal))
    schema = validate_core(db)
    identity_schema = validate_schema(db, schema["database_id"], create=False)
    snapshots = []
    total_bytes = 0
    for mention in mentions:
        try:
            row = store._get(db, mention["memory_id"], owning=False, principal=principal)
        except ValueError:
            _refuse()
        result = db.execute(f"""SELECT m.* FROM memories m
            WHERE m.id=? AND m.namespace=? AND m.workspace IN (?, 'global')
              AND {policy_sql}""",
            (mention["memory_id"], store.namespace, store.workspace,
             effective, effective, effective, 0)).fetchone()
        entity = db.execute("SELECT 1 FROM memory_entities WHERE memory_id=? AND entity_name=?",
                            (mention["memory_id"], mention["entity_name"])).fetchone()
        if result is None or entity is None:
            _refuse()
        row = dict(result)
        decision = support_decision(row, threshold=store.support_threshold,
                                    threshold_version=store.threshold_version,
                                    applicable_revision=True)
        if not decision.supported:
            _refuse()
        content_bytes = row["content"].encode("utf-8")
        total_bytes += len(content_bytes)
        if total_bytes > MAX_CONTENT_BYTES:
            raise ValueError("review source material exceeds 16384 bytes")
        snapshots.append({
            "memory_id": mention["memory_id"], "entity_name": mention["entity_name"],
            "content": row["content"], "content_sha256": hashlib.sha256(content_bytes).hexdigest(),
            "source": row["source"], "provenance_status": row.get("provenance_status"),
            "provenance_hash": row.get("provenance_hash"), "created_at": row["created_at"],
            "t_valid": row.get("t_valid"), "t_invalid": row.get("t_invalid"),
        })
    actor = _actor(principal)
    material = {
        "version": VERSION, "database_id": schema["database_id"],
        "namespace": store.namespace, "workspace": store.workspace,
        "actor": actor, "canonical_entity_id": canonical_entity_id,
        "mentions": [{k: v for k, v in item.items() if k != "content"} for item in snapshots],
    }
    review_hash = hashlib.sha256(json.dumps(
        material, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    if identity_schema:
        for mention in mentions:
            existing = db.execute(f"SELECT 1 FROM {LINKS} WHERE namespace=? AND workspace=? "
                                  "AND memory_id=? AND entity_name=?",
                                  (store.namespace, store.workspace,
                                   mention["memory_id"], mention["entity_name"])).fetchone()
            if existing:
                _refuse()
    return {"version": VERSION, "canonical_entity_id": canonical_entity_id,
            "review_hash": review_hash, "mentions": snapshots,
            "scope": {"namespace": store.namespace, "workspace": store.workspace},
            "policy": "explicit_source_identity_not_entailment"}


def preview(store, mentions, principal=None):
    clean = _mentions(mentions)
    canonical_entity_id = str(uuid.uuid4())
    with store._connection() as db:
        own_snapshot = not db.in_transaction
        if own_snapshot:
            db.execute("BEGIN")
        try:
            result = _snapshot(store, db, clean, canonical_entity_id, principal)
        finally:
            if own_snapshot and db.in_transaction:
                db.rollback()
    return result


def link(store, mentions, canonical_entity_id, review_hash, confirmed, principal=None):
    clean = _mentions(mentions)
    if confirmed is not True:
        raise ValueError("confirmed must be true to link reviewed entity mentions")
    try:
        canonical_entity_id = str(uuid.UUID(canonical_entity_id))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("canonical_entity_id must be a UUID from the preview") from None
    if not isinstance(review_hash, str) or len(review_hash) != 64:
        raise ValueError("review_hash must be a SHA-256 digest from the preview")
    actor = json.dumps(_actor(principal), separators=(",", ":"))
    with store.transaction() as db:
        core = validate_core(db)
        validate_schema(db, core["database_id"], create=True)
        current = _snapshot(store, db, clean, canonical_entity_id, principal)
        if not hmac.compare_digest(current["review_hash"], review_hash):
            raise ValueError("entity identity review is stale; request a new preview")
        if db.execute(f"SELECT 1 FROM {LINKS} WHERE canonical_entity_id=? LIMIT 1",
                      (canonical_entity_id,)).fetchone():
            _refuse()
        created_at = store._now(db)
        link_ids = []
        for mention in clean:
            link_id = str(uuid.uuid4())
            snapshot = next(item for item in current["mentions"]
                            if item["memory_id"] == mention["memory_id"]
                            and item["entity_name"] == mention["entity_name"])
            db.execute(f"INSERT INTO {LINKS} VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (link_id, canonical_entity_id, store.namespace, store.workspace,
                        mention["memory_id"], mention["entity_name"], review_hash,
                        snapshot["content_sha256"], actor, created_at))
            link_ids.append(link_id)
        return {"version": VERSION, "canonical_entity_id": canonical_entity_id,
                "link_ids": link_ids, "review_hash": review_hash,
                "linked_mentions": len(link_ids), "state": "linked"}


def revoke(store, link_id, reason, confirmed, principal=None):
    if not isinstance(link_id, str) or not link_id.strip() or len(link_id.encode()) > 256:
        raise ValueError("link_id must be a nonempty string of at most 256 bytes")
    if not isinstance(reason, str) or not reason.strip() or len(reason.encode()) > 1024:
        raise ValueError("reason must be a nonempty string of at most 1024 bytes")
    if confirmed is not True:
        raise ValueError("confirmed must be true to revoke an entity identity link")
    actor = json.dumps(_actor(principal), separators=(",", ":"))
    with store.transaction() as db:
        core = validate_core(db)
        if not validate_schema(db, core["database_id"], create=False):
            _refuse()
        row = db.execute(f"SELECT * FROM {LINKS} WHERE link_id=? AND namespace=? AND workspace=?",
                         (link_id, store.namespace, store.workspace)).fetchone()
        if row is None:
            _refuse()
        try:
            store._get(db, row["memory_id"], owning=False, principal=principal)
        except ValueError:
            _refuse()
        if db.execute(f"SELECT 1 FROM {REVOCATIONS} WHERE link_id=?", (link_id,)).fetchone():
            return {"version": VERSION, "link_id": link_id, "state": "revoked"}
        db.execute(f"INSERT INTO {REVOCATIONS} VALUES(?,?,?,?,?,?,?,?)",
                   (str(uuid.uuid4()), link_id, row["canonical_entity_id"],
                    store.namespace, store.workspace, reason.strip(), actor, store._now(db)))
        return {"version": VERSION, "link_id": link_id, "state": "revoked"}


def identity_neighbors(store, db, source_id, entity_name, *, scope, scope_params,
                       policy_sql, temporal_params, prefetch, limit):
    """Read bounded active reviewed-link neighbors for one visible mention."""
    own_snapshot = not db.in_transaction
    if own_snapshot:
        db.execute("BEGIN")
    try:
        source_scope = scope.replace("m.", "sm.")
        source_policy = policy_sql.replace("m.", "sm.")
        source = db.execute(f"SELECT sm.* FROM memories sm WHERE sm.id=? AND {source_scope} "
                            f"AND {source_policy} AND EXISTS (SELECT 1 FROM memory_entities sme "
                            "WHERE sme.memory_id=sm.id AND sme.entity_name=?)",
                            (source_id, *scope_params, *temporal_params,
                             int(prefetch), entity_name,
                             )).fetchone()
        if source is None:
            return []
        from palimpsest.retrieval import support_decision
        source_decision = support_decision(dict(source), threshold=store.support_threshold,
                                           threshold_version=store.threshold_version,
                                           applicable_revision=True)
        if not source_decision.supported:
            return []
        if not validate_schema(db, create=False):
            return []
        rows = db.execute(f"""SELECT m.*, target.entity_name AS _identity_target_entity,
             source.canonical_entity_id AS _identity_canonical_entity_id,
             source.review_hash AS _identity_review_hash,
             source.source_hash AS _identity_source_hash,
             target.source_hash AS _identity_target_hash,
             sm.content AS _identity_source_content
        FROM {LINKS} source
        JOIN {LINKS} target ON target.canonical_entity_id=source.canonical_entity_id
        JOIN memories sm ON sm.id=source.memory_id
        JOIN memory_entities me ON me.memory_id=target.memory_id AND me.entity_name=target.entity_name
        JOIN memories m ON m.id=target.memory_id
        WHERE source.memory_id=? AND source.entity_name=?
          AND source.namespace=? AND source.workspace=?
          AND target.namespace=source.namespace AND target.workspace=source.workspace
          AND target.review_hash=source.review_hash
          AND target.memory_id!=source.memory_id
          AND {scope} AND {policy_sql}
          AND NOT EXISTS (SELECT 1 FROM {REVOCATIONS} r WHERE r.link_id=source.link_id)
          AND NOT EXISTS (SELECT 1 FROM {REVOCATIONS} r WHERE r.link_id=target.link_id)
          AND EXISTS (SELECT 1 FROM {LINKS} peer
              WHERE peer.canonical_entity_id=source.canonical_entity_id
                AND NOT EXISTS (SELECT 1 FROM {REVOCATIONS} r WHERE r.link_id=peer.link_id))
        ORDER BY target.memory_id, target.entity_name LIMIT ?""",
        (source_id, entity_name, store.namespace, store.workspace,
         *scope_params, *temporal_params, int(prefetch), limit)).fetchall()
        eligible = []
        for row in rows:
            if (hashlib.sha256(row["_identity_source_content"].encode("utf-8")).hexdigest()
                    != row["_identity_source_hash"]
                    or hashlib.sha256(row["content"].encode("utf-8")).hexdigest()
                    != row["_identity_target_hash"]):
                continue
            eligible.append(row)
        return eligible
    finally:
        if own_snapshot and db.in_transaction:
            db.rollback()
