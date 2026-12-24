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

Protected review additionally requires the exact previewed immutable review
envelope: a server-side preview records the reviewed candidate identity,
revision, content hashes, writer/source identity, namespace/workspace, scope,
reviewed source/category metadata and a wall-clock expiry.  Approval checks the
live reviewer grant, the envelope digest and every trusted field inside the
serialized decision transaction; an expired preview or any changed value is
refused without promoting.  Legacy non-protected approval behavior is unchanged.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import uuid

from contracts.operations import ConflictError, IdempotencyConflict, RequestDenied

from palimpsest.store import validate_string

REVIEW_VERSION = 'candidate-review-v1'
ENVELOPE_VERSION = 'candidate-review-envelope-v1'
PREVIEW_TTL_SECONDS = 300
_SHA256 = re.compile(r'[0-9a-f]{64}')


def _utcnow():
    return datetime.now(timezone.utc)


def _iso_utc(value):
    value = value.astimezone(timezone.utc)
    return value.strftime('%Y-%m-%dT%H:%M:%S.') + f'{value.microsecond // 1000:03d}Z'


def _parse_utc(value):
    if not isinstance(value, str) or 'T' not in value:
        raise ValueError('timezone-aware ISO 8601 timestamp required')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('timezone-aware ISO 8601 timestamp required')
    return parsed.astimezone(timezone.utc)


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
    CREATE TABLE IF NOT EXISTS candidate_review_previews (
        envelope_sha256 TEXT PRIMARY KEY,
        namespace TEXT NOT NULL, workspace TEXT NOT NULL,
        candidate_id TEXT NOT NULL, reviewer_principal_id TEXT NOT NULL,
        revision TEXT NOT NULL, envelope_json TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
    CREATE INDEX IF NOT EXISTS candidate_review_previews_candidate
        ON candidate_review_previews(candidate_id);
    CREATE TRIGGER IF NOT EXISTS candidate_review_previews_no_update
        BEFORE UPDATE ON candidate_review_previews BEGIN
        SELECT RAISE(ABORT, 'candidate review previews are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS candidate_review_previews_no_delete
        BEFORE DELETE ON candidate_review_previews BEGIN
        SELECT RAISE(ABORT, 'candidate review previews are immutable'); END;
    CREATE TABLE IF NOT EXISTS candidate_review_rejections (
        id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
        candidate_id TEXT NOT NULL UNIQUE, source_turn_id TEXT NOT NULL,
        statement_sha256 TEXT NOT NULL, actor_json TEXT NOT NULL,
        reviewer_principal_id TEXT NOT NULL, reviewer_credential_id TEXT NOT NULL,
        review_envelope_sha256 TEXT NOT NULL, revision TEXT NOT NULL,
        reason TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
    CREATE TRIGGER IF NOT EXISTS candidate_review_rejections_no_update
        BEFORE UPDATE ON candidate_review_rejections BEGIN
        SELECT RAISE(ABORT, 'candidate review rejections are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS candidate_review_rejections_no_delete
        BEFORE DELETE ON candidate_review_rejections BEGIN
        SELECT RAISE(ABORT, 'candidate review rejections are immutable'); END;
    CREATE TRIGGER IF NOT EXISTS candidate_review_rejections_no_replace
        BEFORE INSERT ON candidate_review_rejections
        WHEN EXISTS (SELECT 1 FROM candidate_review_rejections
                     WHERE id=NEW.id OR candidate_id=NEW.candidate_id)
        BEGIN SELECT RAISE(ABORT, 'candidate review rejections are immutable'); END;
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


def _rejection_result(row, event, replayed=False):
    out = dict(row)
    out['rejection_event'] = {
        'id': event['id'],
        'source_turn_id': event['source_turn_id'],
        'statement_sha256': event['statement_sha256'],
        'actor': json.loads(event['actor_json']),
        'reviewer_principal_id': event['reviewer_principal_id'],
        'reviewer_credential_id': event['reviewer_credential_id'],
        'review_envelope_sha256': event['review_envelope_sha256'],
        'revision': event['revision'],
        'reason': event['reason'],
        'created_at': event['created_at'],
    }
    out['replayed'] = replayed
    return out


def _candidate_revision(row):
    """Stable revision over the reviewed proposal identity/metadata.

    Mutable decision fields (status/memory_id/error) are excluded so an exact
    replay of the approved preview still verifies after the terminal transition.
    """
    data = dict(row)
    keys = ('id', 'namespace', 'workspace', 'content', 'source', 'category',
            'agent', 'deployment', 'session', 'provenance', 'source_turn_id',
            'claim_type', 'proposed_scope', 'expires_at', 'idempotency_key')
    payload = {key: data.get(key) for key in keys}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=True).encode('utf-8')).hexdigest()


def _canonical_envelope(envelope):
    return json.dumps(envelope, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def _envelope_digest(envelope):
    return hashlib.sha256(_canonical_envelope(envelope).encode('utf-8')).hexdigest()


def _load_review_target(store, db, id, principal, protected):
    """Resolve one reviewable proposal and verify its structural evidence fence."""
    from .candidate_capture import EXTRACTOR_VERSION
    from palimpsest.domains.knowledge.source_turns import actor_key, approval_evidence, candidate_authorize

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
    return {
        'row': row, 'source_id': source_id, 'turn': turn,
        'provenance': provenance, 'receipt_actor': receipt_actor,
        'owner_agent': owner_agent, 'owner_deployment': owner_deployment,
        'actor': actor, 'bound_agent': bound_agent,
        'bound_deployment': bound_deployment,
        'stored_sha': statement_sha256(row['content']),
    }


def _envelope_fields(store, target, expires_at):
    from palimpsest.domains.knowledge.ingestion import content_hash

    row = target['row']
    turn = target['turn']
    return {
        'version': ENVELOPE_VERSION,
        'candidate_id': row['id'],
        'revision': _candidate_revision(row),
        'content_hash': content_hash(row['content']),
        'statement_sha256': target['stored_sha'],
        'receipt_content_hash': turn['content_hash'],
        'source_turn_id': row['source_turn_id'],
        'writer': {
            'agent': target['owner_agent'],
            'deployment': target['owner_deployment'],
            'proposal_agent': target['bound_agent'],
            'proposal_deployment': target['bound_deployment'],
            'source_identity': target['receipt_actor'],
        },
        'namespace': store.namespace,
        'workspace': store.workspace,
        'scope': 'workspace',
        'metadata': {'source': row['source'], 'category': row['category']},
        'claim_type': row['claim_type'],
        'expires_at': expires_at,
    }


def preview(store, id, principal=None):
    """Preview one immutable review envelope with a bounded wall-clock expiry.

    In legacy shared-trust mode preview is a non-persisting read: it computes
    the envelope from the current proposal inside a validated read transaction
    and writes no preview row or schema.  In protected mode the same operation
    persistently prepares the server-owned review envelope for later exact
    approval/rejection; it is classified as a write operation, requires the
    live separate reviewer capability and records an audit event.
    """
    validate_string(id, 'id')
    protected = bool(getattr(store, '_protected_review', False))
    if not protected:
        with store.read_connection() as db:
            target = _load_review_target(store, db, id, principal, False)
            row = target['row']
            if row['status'] != 'pending' or row['memory_id']:
                raise ValueError('candidate cannot be previewed')
            now = _utcnow()
            expires_at = _iso_utc(now + timedelta(seconds=PREVIEW_TTL_SECONDS))
            envelope = _envelope_fields(store, target, expires_at)
            digest = _envelope_digest(envelope)
            return {**envelope, 'review_envelope_sha256': digest}

    cached = tuple(getattr(principal, 'capabilities', ()) if principal is not None else ())
    if ('proposal_review' not in cached or 'proposal_submit' in cached
            or principal is None):
        raise RequestDenied('reserved to a separate project reviewer capability')
    with store.transaction() as db:
        initialize(store, db)
        from palimpsest.domains.storage.security import require_live_protected_capability
        require_live_protected_capability(db, store, principal, 'proposal_review')
        target = _load_review_target(store, db, id, principal, True)
        row = target['row']
        if row['status'] != 'pending' or row['memory_id']:
            raise ConflictError('candidate cannot be previewed')
        now = _utcnow()
        expires_at = _iso_utc(now + timedelta(seconds=PREVIEW_TTL_SECONDS))
        envelope = _envelope_fields(store, target, expires_at)
        digest = _envelope_digest(envelope)
        existing = db.execute(
            'SELECT 1 FROM candidate_review_previews WHERE envelope_sha256=?',
            (digest,)).fetchone()
        if existing is None:
            db.execute(
                'INSERT INTO candidate_review_previews(envelope_sha256,namespace,workspace,'
                'candidate_id,reviewer_principal_id,revision,envelope_json,expires_at) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (digest, store.namespace, store.workspace, id,
                 principal.principal_id, envelope['revision'],
                 _canonical_envelope(envelope), expires_at))
        store.audit_event(None, json.dumps(target['actor']),
                          'candidate_review_preview', id, 'ok',
                          details={'review_envelope_sha256': digest,
                                   'revision': envelope['revision']})
        return {**envelope, 'review_envelope_sha256': digest}


def _verify_preview_envelope(store, db, target, principal, review_envelope_sha256,
                             expected_revision, source, category):
    row = target['row']
    if not isinstance(review_envelope_sha256, str) or not _SHA256.fullmatch(review_envelope_sha256):
        raise ConflictError('review_envelope_sha256 must be the exact previewed SHA-256')
    request = db.execute(
        'SELECT * FROM candidate_review_previews WHERE envelope_sha256=? AND namespace=? AND workspace=?',
        (review_envelope_sha256, store.namespace, store.workspace)).fetchone()
    if request is None:
        raise ConflictError('review preview not available')
    if (request['candidate_id'] != row['id']
            or request['reviewer_principal_id'] != principal.principal_id):
        raise ConflictError('review preview not available')
    try:
        envelope = json.loads(request['envelope_json'])
    except (TypeError, ValueError):
        raise ConflictError('review preview envelope is invalid') from None
    if (not isinstance(envelope, dict)
            or _envelope_digest(envelope) != review_envelope_sha256
            or request['revision'] != envelope.get('revision')):
        raise ConflictError('review preview envelope integrity check failed')
    # Rebuild the trusted envelope from the live row inside this transaction.
    current = _envelope_fields(store, target, envelope.get('expires_at'))
    if current != envelope:
        raise ConflictError('review preview does not match the current proposal')
    if expected_revision is not None and expected_revision != envelope['revision']:
        raise ConflictError('review revision does not match the preview')
    now = _utcnow()
    try:
        expires = _parse_utc(envelope.get('expires_at'))
    except (TypeError, ValueError):
        raise ConflictError('review preview expiry is invalid') from None
    if now >= expires:
        raise ConflictError('review preview expired')
    row_expires = row['expires_at'] if 'expires_at' in row.keys() else None
    if row_expires is not None:
        try:
            if now >= _parse_utc(row_expires):
                raise ConflictError('candidate preview expired')
        except (TypeError, ValueError):
            raise ConflictError('candidate preview expiry is invalid') from None
    metadata = envelope.get('metadata') or {}
    if source is not None and source != metadata.get('source'):
        raise ConflictError('reviewer source does not match the previewed envelope')
    if category is not None and category != metadata.get('category'):
        raise ConflictError('reviewer category does not match the previewed envelope')
    return metadata


def reject(store, id, error=None, request_id=None, principal=None,
           review_envelope_sha256=None, expected_revision=None):
    """Reject one proposal in protected mode under the exact reviewed envelope.

    Runs in the same serialized write transaction as the live reviewer grant
    check, current proposal/receipt envelope recomputation, wall-clock expiry,
    pending transition and immutable rejection attribution.  Exact request_id
    retries return the cached original response; a fresh repeat observes the
    same terminal decision with replayed=True.  The immutable rejection event
    ID is the decision identity.
    """
    validate_string(id, 'id')
    validate_string(error, 'error', allow_none=True)
    validate_string(request_id, 'request_id', allow_none=True)
    reason = error.strip() if error is not None else None
    if error is not None and not reason:
        raise ValueError('rejection reason cannot be empty')
    if reason is not None and len(reason) > 500:
        raise ValueError('rejection reason must be at most 500 characters')
    if expected_revision is not None and (
            not isinstance(expected_revision, str) or not 1 <= len(expected_revision) <= 128):
        raise ValueError('expected_revision must be bounded text from the preview')
    with store.transaction() as db:
        from palimpsest.domains.storage.security import require_live_protected_capability
        require_live_protected_capability(db, store, principal, 'proposal_review')
        if review_envelope_sha256 is None:
            raise ConflictError('protected review requires the exact previewed review envelope')
        initialize(store, db)
        target = _load_review_target(store, db, id, principal, True)
        row = target['row']
        _verify_preview_envelope(store, db, target, principal,
                                 review_envelope_sha256, expected_revision,
                                 None, None)
        actor = target['actor']
        revision = _candidate_revision(row)
        payload = dict(id=id, error=reason,
                       review_envelope_sha256=review_envelope_sha256,
                       expected_revision=expected_revision, actor=actor,
                       namespace=store.namespace, workspace=store.workspace)
        idem = store._check_idempotency(db, 'candidate_reject', payload, request_id)
        if isinstance(idem, dict):
            return idem
        if row['status'] == 'rejected':
            if row['error'] != reason:
                raise ConflictError('candidate rejection reason already recorded')
            event = db.execute(
                'SELECT * FROM candidate_review_rejections WHERE candidate_id=? '
                'AND namespace=? AND workspace=?',
                (id, store.namespace, store.workspace)).fetchone()
            if (event is None
                    or event['statement_sha256'] != target['stored_sha']
                    or event['actor_json'] != json.dumps(actor)
                    or event['reviewer_principal_id'] != principal.principal_id
                    or event['reviewer_credential_id'] != principal.credential_id
                    or event['review_envelope_sha256'] != review_envelope_sha256
                    or event['revision'] != revision):
                raise ConflictError('review rejection evidence not available')
            result = _rejection_result(row, event, replayed=True)
            store._save_idempotent_result(db, request_id, 'candidate_reject', idem, result)
            return result
        if row['status'] != 'pending' or row['memory_id']:
            raise ConflictError('only pending candidates can be rejected')
        changed = db.execute(
            "UPDATE semantic_candidates SET status='rejected',error=?,"
            "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
            "WHERE id=? AND namespace=? AND workspace=? AND status='pending'",
            (reason, id, store.namespace, store.workspace),
        ).rowcount
        if changed != 1:
            raise ConflictError('candidate status changed during review')
        event_id = str(uuid.uuid4())
        db.execute(
            'INSERT INTO candidate_review_rejections(id,namespace,workspace,'
            'candidate_id,source_turn_id,statement_sha256,actor_json,'
            'reviewer_principal_id,reviewer_credential_id,review_envelope_sha256,'
            'revision,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (event_id, store.namespace, store.workspace, id, target['source_id'],
             target['stored_sha'], json.dumps(actor), principal.principal_id,
             principal.credential_id, review_envelope_sha256, revision, reason))
        row = db.execute(
            'SELECT * FROM semantic_candidates WHERE id=? AND namespace=? AND workspace=?',
            (id, store.namespace, store.workspace)).fetchone()
        event = db.execute(
            'SELECT * FROM candidate_review_rejections WHERE id=?', (event_id,)).fetchone()
        result = _rejection_result(row, event, replayed=False)
        store._save_idempotent_result(db, request_id, 'candidate_reject', idem, result)
        store.audit_event(request_id, json.dumps(actor), 'candidate_reject', id, 'ok',
                          details={'statement_sha256': target['stored_sha'],
                                   'review_envelope_sha256': review_envelope_sha256,
                                   'revision': revision,
                                   'rejection_event': event_id})
        return result


def approve(store, id, confirmed_content_sha256, source=None, category=None, request_id=None,
            principal=None, review_envelope_sha256=None, expected_revision=None):
    """Promote one explicit-batch proposal after independent reviewer confirmation."""
    from .capture_consent import require_id
    from palimpsest.domains.knowledge.ingestion import content_hash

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
    if expected_revision is not None and (
            not isinstance(expected_revision, str) or not 1 <= len(expected_revision) <= 128):
        raise ValueError('expected_revision must be bounded text from the preview')
    if protected and review_envelope_sha256 is None:
        raise ConflictError('protected review requires the exact previewed review envelope')

    with store.transaction() as db:
        initialize(store, db)
        if principal is not None and hasattr(principal, 'role'):
            if not protected:
                from palimpsest.domains.storage.security import CredentialRegistry
                CredentialRegistry.require(principal, 'read-write', store.workspace)
            else:
                from palimpsest.domains.storage.security import require_live_protected_capability
                require_live_protected_capability(db, store, principal, 'proposal_review')
        target = _load_review_target(store, db, id, principal, protected)
        row = target['row']
        source_id = target['source_id']
        turn = target['turn']
        stored_sha = target['stored_sha']
        actor = target['actor']
        owner_agent = target['owner_agent']
        owner_deployment = target['owner_deployment']
        metadata = None
        consent_revision = None
        if protected:
            metadata = _verify_preview_envelope(
                store, db, target, principal, review_envelope_sha256,
                expected_revision, source, category)
            consent_revision = _candidate_revision(row)
        # Reviewer confirmation is of the exact stored statement, nothing else.
        if stored_sha != confirmed_content_sha256:
            raise (ConflictError if protected else IdempotencyConflict)(
                'confirmed statement does not match the stored proposal')
        policy = require_id(store, db, id, category)
        payload = dict(id=id, confirmed_content_sha256=confirmed_content_sha256, source=source, category=category,
                       actor=actor, consent_version=policy['version'])
        if protected:
            payload['review_envelope_sha256'] = review_envelope_sha256
            payload['expected_revision'] = expected_revision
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
        if protected:
            assert metadata is not None
            memory_source = source if source is not None else metadata['source']
            memory_category = category if category is not None else metadata['category']
        else:
            memory_source = source or 'candidate-review:' + id
            memory_category = category or row['category']
        # Scope is the capture contract (workspace); neither the proposal row nor
        # the caller can widen it.
        memory = store._insert(db, row['content'], memory_source, memory_category,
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
        details = {'statement_sha256': stored_sha, 'source_turn_id': source_id,
                   'consent_version': policy['version'], 'review_event': event_id}
        if protected:
            details['review_envelope_sha256'] = review_envelope_sha256
            details['revision'] = consent_revision
        store.audit_event(request_id, json.dumps(actor), 'candidate_review_approve', id, 'ok',
                          details=details)
        return result
