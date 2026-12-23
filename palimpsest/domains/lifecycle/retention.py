"""Explicit, fail-closed retention of standalone memory payloads.

Immutable/source evidence is a hold, never silently rewritten. This is logical
payload purge, not secure deletion of SQLite pages, backups or external sources.
"""
import hashlib
import json
import os
import sqlite3
from pathlib import Path

from contracts.operations import IdempotencyConflict

from palimpsest.domains.operations.audit import canonical
from palimpsest.domains.knowledge.improvements import _utc
from palimpsest.store import validate_string

VERSION = 'retention-purge-v1'


def initialize(store):
    with store._connection(write=True) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS retention_receipts (
            request_id TEXT PRIMARY KEY, namespace TEXT NOT NULL,
            workspace TEXT NOT NULL, actor_json TEXT NOT NULL,
            receipt_json TEXT NOT NULL, audit_event_id INTEGER NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS retention_receipts_no_update
            BEFORE UPDATE ON retention_receipts BEGIN
            SELECT RAISE(ABORT, 'retention receipts are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS retention_receipts_no_delete
            BEFORE DELETE ON retention_receipts BEGIN
            SELECT RAISE(ABORT, 'retention receipts are immutable'); END;
        """)


def actor(principal):
    return [getattr(principal, k, None) for k in ('agent', 'deployment', 'workspace')]


def _audit_actor(principal):
    return ':'.join((principal.agent, principal.deployment)) if principal else 'direct'


def _audit_details(result):
    return {key: result[key] for key in ('receipt_hash', 'counts', 'policy_version')}


def authorize(store, db, fact_id, principal):
    row = store._get(db, fact_id, owning=True, principal=principal)
    if principal is not None:
        if principal.workspace != store.workspace or (row['owner_agent'], row['owner_deployment']) != (principal.agent, principal.deployment):
            raise ValueError('memory not available')
    return row


def timestamp(value):
    if not isinstance(value, str) or _utc(value) is None:
        raise ValueError('now/expires_at must be a valid ISO 8601 timestamp')
    return _utc(value)


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _history_object(pairs):
    result = {}
    for key, value in pairs:
        if not key or key in result:
            raise ValueError('ambiguous vector history object')
        result[key] = value
    return result


def _scan_vector_history(conn):
    """Fact IDs whose records still exist in vector-migration history.

    Journal rollback snapshots (``previous``) and staged ``pm_stage_*`` records
    are retained derivable material: the rollback path can restore them and
    their metadata can carry payload plaintext. History is read exactly as
    stored; nothing here rewrites, bypasses or erases migration state.
    """
    from palimpsest.vector_migration import JOURNAL
    objects = list(conn.execute("SELECT name,type FROM sqlite_master WHERE type IN ('table','view')"))
    if any(kind != 'table' and (name == JOURNAL or name.startswith('pm_stage_')) for name, kind in objects):
        raise ValueError('vector migration history is unreadable; expected history tables')
    tables = [name for name, kind in objects if kind == 'table']
    keys = set()
    if JOURNAL in tables:
        for previous, in conn.execute('SELECT previous FROM ' + _quoted(JOURNAL)):
            try:
                snapshot = json.loads(previous, object_pairs_hook=_history_object)
            except (TypeError, ValueError, RecursionError):
                raise ValueError('vector migration history is unreadable; repair or retire the snapshot before retention') from None
            if not isinstance(snapshot, dict):
                raise ValueError('vector migration history is unreadable; repair or retire the snapshot before retention')
            keys.update(key for key, raw in snapshot.items() if raw is not None)
    for table in tables:
        if table.startswith('pm_stage_'):
            for key, in conn.execute('SELECT key FROM ' + _quoted(table)):
                if not isinstance(key, str) or not key:
                    raise ValueError('vector migration history is unreadable; repair or retire the snapshot before retention')
                keys.add(key)
    return keys


def retained_vector_keys(store, db):
    """Retained vector-migration history keys on the configured backend surface.

    Discovery follows the configured backend location: PALIMPSEST_VECTOR_DB or
    the store-adjacent default the research layer opens. A missing default file
    means no discovered vector history. An explicitly configured missing or
    unreadable database fails closed
    instead of assuming clean history. Vector databases written by explicit
    CLI migration paths outside this surface are not discovered here; that
    limit and the owner integration proposal are documented in
    docs/retention-vector-history-boundary.md.
    """
    configured = 'PALIMPSEST_VECTOR_DB' in os.environ
    path = os.environ.get('PALIMPSEST_VECTOR_DB', store._path + '.vectors.sqlite3')
    conn = None
    try:
        if not path:
            raise ValueError('vector history location is unknown; retention cannot verify migration history')
        if os.path.exists(path) and os.path.exists(store._path) and os.path.samefile(path, store._path):
            return _scan_vector_history(db)
        if not configured and not os.path.lexists(path):
            return set()
        conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
        # One consistent read snapshot across journal and staging tables. Never
        # open a writable backend constructor or trust executable schema here.
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('BEGIN')
        # An existing empty/foreign file is not a known clean vector backend.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='palimpsest_vectors'").fetchone() is None:
            raise ValueError('vector migration history is unreadable; expected vector backend')
        conn.execute('SELECT key,vector,metadata FROM palimpsest_vectors LIMIT 0')
        return _scan_vector_history(conn)
    except (sqlite3.Error, OSError):
        raise ValueError('vector migration history is unreadable; retention cannot verify migration history') from None
    finally:
        if conn is not None:
            conn.close()


def retained_material(store, db, row):
    """Conservative hold on linked retained records and exact payload copies.

    Unknown extension tables are not assumed disposable. No evidence/source,
    replay, audit, or unrelated memory is ever rewritten by this operation.
    Linked derivatives require a separate evidence-aware erasure policy.
    """
    ident, content = row['id'], row['content']
    if row['parent_id'] or row['superseded_by'] or row['document_name']:
        return True
    if any(isinstance(v, str) and content and content in v for k, v in row.items() if k != 'content'):
        return True
    disposable = {'memory_fts', 'embeddings', 'uncertainty', 'memory_entities', 'entities', 'retention'}
    content_free = {'forget_events', 'forget_cleanup_jobs', 'vector_materializations',
                    'audit_events', 'audit_chain', 'retention_receipts'}
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    for table in tables:
        if table in disposable or table.startswith(('sqlite_', 'memory_fts_')):
            continue
        columns = [r[1] for r in db.execute('PRAGMA table_info(' + _quoted(table) + ')')]
        clauses, params = [], []
        for col in columns:
            value = 'CAST(' + _quoted(col) + ' AS TEXT)'
            if table not in content_free and table != 'memories':
                clauses.append('instr(' + value + ',?)>0')
                params.append(ident)
            if content:
                clauses.append('instr(' + value + ',?)>0')
                params.append(content)
        if not clauses:
            continue
        query = 'SELECT 1 FROM ' + _quoted(table) + ' WHERE (' + ' OR '.join(clauses) + ')'
        if table == 'memories':
            query += ' AND id!=?'
            params.append(ident)
            # Reverse revision links must hold even if the selected endpoint is corrupt.
            if db.execute('SELECT 1 FROM memories WHERE parent_id=? OR superseded_by=?', (ident, ident)).fetchone():
                return True
        if db.execute(query + ' LIMIT 1', params).fetchone():
            return True
    return False


def pending_vector_jobs(store, db, principal):
    """Registered obligations for authorized retention records, including purged.

    Do not use the runnable-job listing: a delayed or previously failed job is
    still outstanding. Completion is only a local outbox acknowledgement, not
    evidence of physical deletion or an inventory of custom backend copies.
    """
    pending = 0
    rows = db.execute("""SELECT j.fact_id,j.status FROM forget_cleanup_jobs j
        JOIN memories m ON m.id=j.fact_id AND m.namespace=j.namespace AND m.workspace=j.workspace
        JOIN retention r ON r.fact_id=m.id
        WHERE j.namespace=? AND j.workspace=? AND j.resource='vector_store'""",
        (store.namespace, store.workspace))
    for row in rows:
        try:
            authorize(store, db, row['fact_id'], principal)
        except ValueError:
            continue
        if row['status'] not in {'pending', 'complete'}:
            raise ValueError('vector cleanup state is unknown; retention cannot certify completion')
        pending += row['status'] == 'pending'
    return pending


def plan(store, db, now, policy_version, principal):
    if policy_version != VERSION:
        raise ValueError('unsupported retention policy version')
    clock = timestamp(now)
    reasons = dict.fromkeys(('expired_delete', 'not_due', 'invalid_deadline', 'policy_hold', 'retained_material', 'already_purged'), 0)
    eligible, fingerprint, scoped = [], [], 0
    rows = db.execute('SELECT m.*,r.expires_at,r.policy FROM memories m JOIN retention r ON r.fact_id=m.id WHERE m.namespace=? AND m.workspace=? ORDER BY m.id', (store.namespace, store.workspace)).fetchall()
    # Vector-migration history is retained derivable evidence outside this
    # database: payload purge must not proceed while it can still restore or
    # disclose the record. The class count covers every scoped intersection,
    # including facts already purged before this boundary existed.
    vector_history = retained_vector_keys(store, db) if rows else set()
    held_by_history = 0
    for raw in rows:
        row = dict(raw)
        try:
            authorize(store, db, row['id'], principal)
        except ValueError:
            continue
        scoped += 1
        in_history = row['id'] in vector_history
        if in_history:
            held_by_history += 1
        expiry = _utc(row['expires_at'])
        if row['conflict_status'] == 'retention_purged':
            reason = 'already_purged'
        elif expiry is None:
            reason = 'invalid_deadline'
        elif expiry > clock:
            reason = 'not_due'
        elif row['policy'] != 'delete':
            reason = 'policy_hold'
        elif in_history or retained_material(store, db, row):
            reason = 'retained_material'
        else:
            reason = 'expired_delete'
            eligible.append(row['id'])
        reasons[reason] += 1
        fingerprint.append([row['id'], row['expires_at'], row['policy'], row['status'], reason])
    result = {'contract_version': VERSION, 'policy_version': policy_version,
              'scope': {'namespace': store.namespace, 'workspace': store.workspace},
              'now': now, 'counts': {'scoped': scoped, 'eligible': len(eligible),
              'blocked': reasons['invalid_deadline'] + reasons['policy_hold'] + reasons['retained_material']},
              'reasons': reasons,
              'cleanup': {'pending_vector_jobs': pending_vector_jobs(store, db, principal)},
              'retained_evidence': {'vector_migration_snapshots': held_by_history}}
    result['preview_hash'] = hashlib.sha256(canonical([result, actor(principal), fingerprint])).hexdigest()
    return result, eligible


def preview(store, now=None, policy_version=VERSION, principal=None):
    with store._connection() as db:
        db.execute('BEGIN') if not db.in_transaction else None
        return plan(store, db, store._now(db) if now is None else now, policy_version, principal)[0]


def _cache_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate cached result key')
    return result


def execute(store, now, policy_version, preview_hash, confirmed, request_id, principal=None):
    validate_string(request_id, 'request_id')
    validate_string(preview_hash, 'preview_hash')
    if confirmed is not True:
        raise ValueError('retention execution requires confirmed=true')
    timestamp(now)
    if policy_version != VERSION:
        raise ValueError('unsupported retention policy version')
    payload = dict(now=now, policy_version=policy_version, preview_hash=preview_hash,
                   confirmed=True, namespace=store.namespace, workspace=store.workspace, actor=actor(principal))
    # Keep the persisted request hash format used by Store._check_idempotency.
    payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    with store.transaction() as db:
        # Only an absent row permits fresh execution. Read result bytes so even
        # malformed SQLite text can be refused after checking request identity.
        cached = db.execute('SELECT operation,payload_hash,CAST(result_json AS BLOB) FROM requests WHERE request_id=?',
                            (request_id,)).fetchone()
        if cached is not None:
            operation, stored_hash, stored_result = cached
            if operation != 'retention_execute' or stored_hash != payload_hash:
                raise IdempotencyConflict('idempotency key conflict')
            try:
                result = json.loads(stored_result, object_pairs_hook=_cache_object)
                if not isinstance(result, dict):
                    raise ValueError('cached result is not an object')
                encoded = canonical(result)
            except (TypeError, ValueError, RecursionError):
                raise ValueError('retention receipt integrity failure') from None
            verified = receipt(store, request_id, principal)
            if not verified['valid'] or canonical(verified['receipt']) != encoded:
                raise ValueError('retention receipt integrity failure')
            return result
        report, ids = plan(store, db, now, policy_version, principal)
        if report['preview_hash'] != preview_hash:
            raise ValueError('retention preview changed; preview again before confirming')
        pending_vectors = 0
        for ident in ids:
            store.forget(ident, principal=principal)
            names = [r[0] for r in db.execute('SELECT entity_name FROM memory_entities WHERE memory_id=?', (ident,))]
            db.execute('DELETE FROM memory_entities WHERE memory_id=?', (ident,))
            for name in names:
                db.execute('DELETE FROM entities WHERE name=? AND NOT EXISTS (SELECT 1 FROM memory_entities WHERE entity_name=?)', (name, name))
            db.execute("UPDATE memories SET content='',conflict_status='retention_purged' WHERE id=? AND namespace=? AND workspace=?", (ident, store.namespace, store.workspace))
            # The final payload update can itself requeue a completed job via
            # source invalidation triggers. Count only after all local writes.
            pending_vectors += db.execute("SELECT count(*) FROM forget_cleanup_jobs WHERE namespace=? AND workspace=? AND fact_id=? AND resource='vector_store' AND status='pending'", (store.namespace, store.workspace, ident)).fetchone()[0]
        outstanding_vectors = pending_vector_jobs(store, db, principal)
        # Local payload purge is not completion while a registered vector
        # obligation or discovered retained snapshot remains, even on a fresh
        # request selecting only records purged by an earlier execution.
        held = report['counts']['blocked'] or report['retained_evidence']['vector_migration_snapshots']
        status = 'partial_policy_hold' if held else (
            'partial_vector_cleanup_pending' if outstanding_vectors else 'local_payload_purge_complete')
        database_id = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
        result = dict(report, request_id=request_id, executed_at=store._now(db),
                      database_id=database_id, actor=actor(principal),
                      status=status,
                      erasure_scope='standalone_local_payload_only',
                      external_vectors='queued_not_certified' if outstanding_vectors else 'no_work')
        result['cleanup'] = {'pending_vector_jobs': outstanding_vectors}
        result['counts'] = dict(report['counts'], local_payloads_purged=len(ids),
                                external_vector_jobs_queued=pending_vectors,
                                external_vector_jobs_pending=outstanding_vectors)
        digest = hashlib.sha256(canonical(result)).hexdigest()
        result['receipt_hash'] = digest
        audit = store.audit_event(request_id, _audit_actor(principal), 'retention_execute', 'retention', 'ok',
                                  details=_audit_details(result))
        db.execute('INSERT INTO retention_receipts VALUES(?,?,?,?,?,?)', (request_id, store.namespace, store.workspace, json.dumps(actor(principal)), json.dumps(result, sort_keys=True), audit['id']))
        store._save_idempotent_result(db, request_id, 'retention_execute', payload_hash, result)
        return result


def receipt(store, request_id, principal=None):
    validate_string(request_id, 'request_id')
    # Standalone verification needs no writer lease. Replay joins the existing
    # write transaction, so the receipt, event and chain always share a snapshot.
    with store.read_session(), store._connection() as db:
        row = db.execute('SELECT * FROM retention_receipts WHERE request_id=? AND namespace=? AND workspace=?', (request_id, store.namespace, store.workspace)).fetchone()
        if row is None:
            raise ValueError('retention receipt not available')
        try:
            stored_actor = json.loads(row['actor_json'])
        except (TypeError, ValueError, RecursionError):
            raise ValueError('retention receipt not available') from None
        if stored_actor != actor(principal):
            raise ValueError('retention receipt not available')
        try:
            result = json.loads(row['receipt_json'])
            if (not isinstance(result, dict)
                    or any(not isinstance(result.get(key), str) or not result[key]
                           for key in ('receipt_hash', 'request_id', 'database_id', 'policy_version'))
                    or not isinstance(result.get('actor'), list)
                    or not isinstance(result.get('scope'), dict)
                    or not isinstance(result.get('counts'), dict)):
                raise ValueError('invalid receipt structure')
            payload = {k: v for k, v in result.items() if k != 'receipt_hash'}
            digest = hashlib.sha256(canonical(payload)).hexdigest()
        except (TypeError, ValueError, RecursionError):
            raise ValueError('retention receipt integrity failure') from None
        event = db.execute("""SELECT details_json FROM audit_events
            WHERE id=? AND namespace=? AND workspace=? AND request_id=? AND principal=?
            AND operation='retention_execute' AND resource='retention' AND outcome='ok'""",
            (row['audit_event_id'], store.namespace, store.workspace, request_id, _audit_actor(principal))).fetchone()
        valid = digest == result['receipt_hash']
        database_id = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
        valid = valid and result.get('request_id') == request_id
        valid = valid and result.get('database_id') == database_id and result.get('actor') == actor(principal)
        valid = valid and result.get('scope') == {'namespace': store.namespace, 'workspace': store.workspace}
        # A valid chain alone does not make a failed or differently bound event
        # evidence of this outcome. Compare canonical JSON to preserve types.
        try:
            valid = (valid and event is not None
                     and canonical(json.loads(event['details_json'])) == canonical(_audit_details(result)))
        except (KeyError, TypeError, ValueError, RecursionError):
            valid = False
        valid = valid and store.audit_verify()['valid']
        return {'receipt': result, 'valid': bool(valid), 'anchored': False,
                'verification_scope': 'local_audit_chain; retain signed audit checkpoint externally for adversarial rewrite detection'}
