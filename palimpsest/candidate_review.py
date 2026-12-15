"""Explicit reviewed approval for source-bound proposals (native reconciliation).

`candidate_propose_batch` enqueues caller-stated statements as *siblings* of an
immutable source-turn receipt.  The receipt only proves that the source turn
was captured by a given actor under a given consent version; it does not prove
the statements.  `candidate_approve` therefore refuses them (`candidate
evidence not available`) and nothing here changes that fence.

This module adds the one path that makes such a proposal promotable: a
reviewer who can already see the proposal re-states, by SHA-256, the exact text
they approve.  The approval is recorded as a NEW immutable review event bound
to the receipt, the reviewer's actor key, the statement hash and the consent
version in force.  The receipt and its candidate list are never widened or
rewritten; the promoted memory cites the review event (``candidate-review:``),
not the receipt, so nobody can mistake a reviewed statement for extracted
source evidence.
"""
import hashlib
import json
import re
import uuid

from contracts.operations import ConflictError, IdempotencyConflict, RequestDenied

from .store import validate_string

REVIEW_VERSION = 'candidate-review-v1'
_SHA256 = re.compile(r'[0-9a-f]{64}')


def initialize(store, db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS candidate_review_events (
        id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
        candidate_id TEXT NOT NULL UNIQUE, source_turn_id TEXT NOT NULL,
        receipt_content_hash TEXT NOT NULL, statement_sha256 TEXT NOT NULL,
        actor_json TEXT NOT NULL, consent_version INTEGER NOT NULL,
        memory_id TEXT NOT NULL, review_version TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
    CREATE TRIGGER IF NOT EXISTS candidate_review_events_no_update
        BEFORE UPDATE ON candidate_review_events BEGIN
        SELECT RAISE(ABORT, 'candidate review events are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS candidate_review_events_no_delete
        BEFORE DELETE ON candidate_review_events BEGIN
        SELECT RAISE(ABORT, 'candidate review events are immutable'); END;
    """)


def statement_sha256(content):
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def _owner_of(receipt_actor):
    if receipt_actor[0] == 'principal':
        return receipt_actor[1], receipt_actor[2]
    return receipt_actor[1], ''


def _result(row, memory, event, replayed=False):
    out = dict(row)
    out.update({k: memory[k] for k in ('visibility', 'content', 'source', 'category')})
    out['review_event'] = {k: event[k] for k in ('id', 'source_turn_id', 'statement_sha256', 'consent_version',
                                                   'review_version', 'created_at')}
    out['review_event']['actor'] = json.loads(event['actor_json'])
    out['replayed'] = replayed
    return out


def approve(store, id, confirmed_content_sha256, source=None, category=None, request_id=None, principal=None):
    """Promote one explicit-batch proposal after independent reviewer confirmation."""
    from .candidate_capture import EXTRACTOR_VERSION
    from .capture_consent import require_id
    from .ingestion import content_hash
    from .source_turns import actor_key, approval_evidence, candidate_authorize

    protected = bool(getattr(store, '_protected_review', False))
    review_capability = (
        principal is not None
        and 'proposal_review' in getattr(principal, 'capabilities', ())
        and 'proposal_submit' not in getattr(principal, 'capabilities', ())
    )
    if protected and (principal is None or not review_capability):
        raise RequestDenied('reserved to a separate project reviewer capability')

    validate_string(id, 'id')
    validate_string(source, 'source', allow_none=True)
    validate_string(category, 'category', allow_none=True)
    validate_string(request_id, 'request_id', allow_none=True)
    if not isinstance(confirmed_content_sha256, str) or not _SHA256.fullmatch(confirmed_content_sha256):
        raise ValueError('confirmed_content_sha256 must be the lowercase hex SHA-256 of the exact statement being approved')

    with store.transaction() as db:
        initialize(store, db)
        if principal is not None and hasattr(principal, 'role'):
            if not protected:
                from .security import CredentialRegistry
                CredentialRegistry.require(principal, 'read-write', store.workspace)
            elif principal.workspace != store.workspace:
                raise RequestDenied('review scope not available')
        # Same visibility fence as inspect/approve: a caller who cannot see the
        # proposal (foreign workspace, other actor's receipt) gets the same error.
        row = candidate_authorize(store, db, id, principal)
        source_id = row['source_turn_id']
        if not source_id:
            raise PermissionError('candidate evidence not available')
        turn = db.execute('SELECT s.*, r.actor_json FROM source_turns s JOIN source_turn_receipts r ON r.source_turn_id=s.id '
                          'WHERE s.id=? AND s.namespace=? AND s.workspace=?', (source_id, store.namespace, store.workspace)).fetchone()
        if turn is None:
            raise PermissionError('candidate evidence not available')
        try:
            provenance = json.loads(row['provenance']) if row['provenance'] else {}
        except ValueError:
            provenance = {}
        receipt_actor = json.loads(turn['actor_json'])
        if turn['candidate_id'] == id:
            # Canonical extracted candidates have immutable span evidence in
            # their receipt. Let the exact-hash review path approve them too;
            # candidate_approve remains available to existing callers.
            _, source_binding = approval_evidence(store, db, id, principal)
            owner_agent = source_binding['owner_agent']
            owner_deployment = source_binding['owner_deployment']
            actor = actor_key(principal) if protected else source_binding['actor']
        else:
            owner_agent, owner_deployment = _owner_of(receipt_actor)
            actor = actor_key(principal) if protected else receipt_actor
        if protected and actor == receipt_actor:
            raise RequestDenied('reviewer must be separate from the proposal principal')
        bound_agent = row['agent'] if row['agent'] is not None else 'anonymous'
        bound_deployment = row['deployment'] if row['deployment'] is not None else ''
        # Structural binding to the explicit batch path: the proposal's replay key
        # must be the one propose_candidates derives from scope, session, source,
        # receipt hash and statement.  A hand-enqueued row claiming the same
        # receipt does not carry it.  This is a structural check, not a secret.
        expected_key = hashlib.sha256(
            f"explicit:{store.namespace}:{store.workspace}:{row['session']}:{provenance.get('source') if isinstance(provenance, dict) else ''}:"
            f"{turn['content_hash']}:{statement_sha256(row['content'])[:16]}".encode()).hexdigest()
        if turn['candidate_id'] == id:
            if ((bound_agent, bound_deployment) != (owner_agent, owner_deployment)
                    or turn['redaction'] != 'none'):
                raise PermissionError('candidate evidence not available')
        elif (not isinstance(provenance, dict)
              or row['idempotency_key'] != expected_key
              or provenance.get('extractor') != EXTRACTOR_VERSION
              or provenance.get('source_turn_id') != source_id
              or provenance.get('source_hash') != turn['content_hash']
              or provenance.get('scope') != f'{store.namespace}/{store.workspace}'
              or row['source'] != 'explicit:' + str(provenance.get('source'))
              or turn['redaction'] != 'none'
              or (bound_agent, bound_deployment) != (owner_agent, owner_deployment)):
            raise PermissionError('candidate evidence not available')
        # Reviewer confirmation is of the exact stored statement, nothing else.
        stored_sha = statement_sha256(row['content'])
        if stored_sha != confirmed_content_sha256:
            raise (ConflictError if protected else IdempotencyConflict)(
                'confirmed statement does not match the stored proposal')
        policy = require_id(store, db, id, category)
        payload = dict(id=id, confirmed_content_sha256=confirmed_content_sha256, source=source, category=category,
                       actor=actor, consent_version=policy['version'])
        idem = store._check_idempotency(db, 'candidate_review_approve', payload, request_id)
        if isinstance(idem, dict):
            return idem
        event = db.execute('SELECT * FROM candidate_review_events WHERE candidate_id=?', (id,)).fetchone()
        promotion = db.execute('SELECT * FROM promotion_events WHERE candidate_id=?', (id,)).fetchone()
        if row['status'] == 'approved' or row['memory_id'] or event is not None or promotion is not None:
            if (event is None or promotion is None or row['status'] != 'approved'
                    or event['memory_id'] != row['memory_id'] or promotion['memory_id'] != row['memory_id']
                    or event['statement_sha256'] != confirmed_content_sha256
                    or event['source_turn_id'] != source_id or json.loads(event['actor_json']) != actor
                    or event['namespace'] != store.namespace or event['workspace'] != store.workspace):
                raise (ConflictError if protected else PermissionError)('promotion evidence not available')
            memory = store._get(db, row['memory_id'], owning=True, principal=principal)
            result = _result(row, memory, event, replayed=True)
            store._save_idempotent_result(db, request_id, 'candidate_review_approve', idem, result)
            return result
        if row['status'] in {'rejected', 'expired'}:
            raise (ConflictError if protected else ValueError)('candidate cannot be approved')
        if row['claim_type'] == 'correction':
            raise ValueError('correction candidates require correction_request target review, not promotion')
        event_id = str(uuid.uuid4())
        memory_type = 'preference' if row['claim_type'] == 'preference' else 'fact'
        # Scope is the capture contract (workspace); neither the proposal row nor
        # the caller can widen it.
        memory = store._insert(db, row['content'], source or 'candidate-review:' + id, category or row['category'],
                               visibility='workspace', memory_type=memory_type,
                               preference_state='active' if memory_type == 'preference' else None,
                               owner_agent=owner_agent, owner_deployment=owner_deployment,
                               provenance_status='verified', provenance_complete=True,
                               provenance_ref='candidate-review:' + event_id, provenance_hash=content_hash(row['content']),
                               provenance_version=REVIEW_VERSION)
        db.execute('INSERT INTO candidate_review_events(id,namespace,workspace,candidate_id,source_turn_id,receipt_content_hash,'
                   'statement_sha256,actor_json,consent_version,memory_id,review_version) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                   (event_id, store.namespace, store.workspace, id, source_id, turn['content_hash'], stored_sha,
                    json.dumps(actor), policy['version'], memory['id'], REVIEW_VERSION))
        db.execute('INSERT INTO promotion_events(id,namespace,workspace,candidate_id,memory_id,source_turn_id,actor,scope) VALUES(?,?,?,?,?,?,?,?)',
                   (str(uuid.uuid4()), store.namespace, store.workspace, id, memory['id'], source_id, json.dumps(actor), 'workspace'))
        db.execute("UPDATE semantic_candidates SET status='approved',memory_id=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),error=NULL WHERE id=?",
                   (memory['id'], id))
        row = db.execute('SELECT * FROM semantic_candidates WHERE id=?', (id,)).fetchone()
        event = db.execute('SELECT * FROM candidate_review_events WHERE id=?', (event_id,)).fetchone()
        result = _result(row, memory, event)
        store._save_idempotent_result(db, request_id, 'candidate_review_approve', idem, result)
        store.audit_event(request_id, json.dumps(actor), 'candidate_review_approve', id, 'ok',
                          details={'statement_sha256': stored_sha, 'source_turn_id': source_id,
                                   'consent_version': policy['version'], 'review_event': event_id})
        return result
