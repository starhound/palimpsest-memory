"""Canonical immutable source receipts; no extraction/promotion in transports.

Only newly captured evidence receives a receipt. Legacy rows are never rewritten
or silently assigned an actor/receipt after the original response was lost.
"""
import hashlib
import json
import unicodedata
import uuid
from datetime import datetime

from contracts.operations import IdempotencyConflict
from .ingestion import content_hash, extract_explicit, redact_secrets
from palimpsest.redaction import POLICY_VERSION, safe_metadata
from palimpsest.domains.review.capture_commitment import content_commitment

RECEIPT_VERSION = 'source-turn-v1'


def initialize(store):
    with store._connection(write=True) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS source_turn_receipts (
            source_turn_id TEXT PRIMARY KEY, actor_json TEXT NOT NULL,
            payload_hash TEXT NOT NULL, receipt_json TEXT NOT NULL
        );
        -- REPLACE can bypass DELETE triggers when recursive_triggers is off.
        CREATE TRIGGER IF NOT EXISTS source_turn_receipts_no_replace
            BEFORE INSERT ON source_turn_receipts
            WHEN EXISTS (SELECT 1 FROM source_turn_receipts WHERE source_turn_id=NEW.source_turn_id)
            BEGIN SELECT RAISE(ABORT, 'source receipts are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS source_turns_no_replace
            BEFORE INSERT ON source_turns
            WHEN EXISTS (SELECT 1 FROM source_turns WHERE id=NEW.id OR
                (namespace=NEW.namespace AND workspace=NEW.workspace AND
                 conversation_id=NEW.conversation_id AND session_id=NEW.session_id AND turn_id=NEW.turn_id))
            BEGIN SELECT RAISE(ABORT, 'source turns are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS source_turn_receipts_no_update
            BEFORE UPDATE ON source_turn_receipts BEGIN
            SELECT RAISE(ABORT, 'source receipts are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS source_turn_receipts_no_delete
            BEFORE DELETE ON source_turn_receipts BEGIN
            SELECT RAISE(ABORT, 'source receipts are immutable'); END;
        """)


def token(value, name):
    # Opaque, case-sensitive identifiers: reject rather than repair/strip.
    if (not isinstance(value, str) or not 1 <= len(value) <= 512
            or any(c.isspace() or unicodedata.category(c).startswith('C') for c in value)):
        raise ValueError(name + ' must be a 1..512 character token without whitespace or control characters')


def actor_key(principal, actor='anonymous'):
    if principal is None:
        return ['direct', actor]
    return ['principal', principal.agent, principal.deployment, principal.workspace]


def authorize(store, db, source_id, principal):
    # Local direct Store/stdio is the existing trusted administrator boundary.
    if principal is None:
        return
    row = db.execute('SELECT r.actor_json FROM source_turn_receipts r JOIN source_turns s ON s.id=r.source_turn_id WHERE s.id=? AND s.namespace=? AND s.workspace=?',
                     (source_id, store.namespace, store.workspace)).fetchone()
    if 'proposal_review' in getattr(principal, 'capabilities', ()):
        if principal.workspace != store.workspace or row is None:
            raise PermissionError('source evidence not available')
        return
    if (principal.workspace != store.workspace or row is None
            or json.loads(row[0]) != actor_key(principal)):
        raise PermissionError('source evidence not available')


def candidate_authorize(store, db, candidate_id, principal):
    row = db.execute('SELECT * FROM semantic_candidates WHERE id=? AND namespace=? AND workspace=?',
                     (candidate_id, store.namespace, store.workspace)).fetchone()
    if row is None:
        raise KeyError('candidate not found')
    # Reverse lookup is essential: clearing the mutable forward link must not
    # turn captured evidence into an unowned manual candidate, even on replay.
    original = db.execute('SELECT id FROM source_turns WHERE candidate_id=?', (candidate_id,)).fetchone()
    if original is not None and original['id'] != row['source_turn_id']:
        raise PermissionError('candidate evidence not available')
    review_capability = 'proposal_review' in getattr(principal, 'capabilities', ()) if principal is not None else False
    if row['source_turn_id']:
        authorize(store, db, row['source_turn_id'], principal)
    elif review_capability:
        if principal.workspace != store.workspace:
            raise PermissionError('candidate evidence not available')
    elif principal is not None and (principal.workspace != store.workspace or
            (row['agent'], row['deployment']) != (principal.agent, principal.deployment)):
        raise PermissionError('candidate evidence not available')
    return row


def approval_evidence(store, db, candidate_id, principal):
    """Resolve promotion authority without trusting mutable proposal scope.

    A source link alone is not attribution. Only the canonical candidate bound
    by its immutable capture receipt can borrow that source's authority. Legacy
    and provider siblings without such evidence require explicit reconciliation.
    Unlinked proposals retain the existing trusted local administration path.
    """
    row = candidate_authorize(store, db, candidate_id, principal)
    source_id = row['source_turn_id']
    owner = actor_key(principal) if principal is not None else ['direct', row['agent'] or 'anonymous']
    agent, deployment = row['agent'], row['deployment']
    scope = 'workspace' if principal is not None else (row['proposed_scope'] or 'global')
    if source_id:
        source = db.execute('SELECT s.*,r.actor_json,r.receipt_json FROM source_turns s JOIN source_turn_receipts r ON r.source_turn_id=s.id WHERE s.id=? AND s.namespace=? AND s.workspace=?',
                            (source_id, store.namespace, store.workspace)).fetchone()
        if source is None:
            raise PermissionError('candidate evidence not available')
        receipt = json.loads(source['receipt_json'])
        recorded = receipt.get('candidate', {})
        source_owner = json.loads(source['actor_json'])
        if source_owner[0] == 'principal':
            agent, deployment = source_owner[1:3]
        else:
            agent, deployment = source_owner[1], ''
        if (source['candidate_id'] != candidate_id or receipt.get('candidate_id') != candidate_id
                or recorded.get('id') != candidate_id or source['redaction'] != 'none'
                or recorded.get('content_hash') != content_hash(row['content'])
                or recorded.get('claim_type') != row['claim_type']
                or row['source'] != 'turn:' + source_id
                or row['proposed_scope'] != 'workspace'
                or (row['agent'], row['deployment']) != (agent, deployment)):
            raise PermissionError('candidate evidence not available')
        # Scope is the capture contract, not a caller-provided proposal field.
        scope = 'workspace'
    elif principal is not None:
        agent, deployment = principal.agent, principal.deployment
        if row['proposed_scope'] not in (None, 'workspace'):
            raise PermissionError('candidate scope not available')
    return row, dict(actor=owner, owner_agent=agent, owner_deployment=deployment,
                     namespace=store.namespace, workspace=store.workspace,
                     source_turn_id=source_id, scope=scope,
                     content_hash=content_hash(row['content']))


def ingest(store, conversation_id, session_id, turn_id, content, actor='anonymous',
           observed_at=None, retention='durable', extractor_version='explicit-v1',
           request_id=None, principal=None):
    from palimpsest.store import validate_string
    for name, value in [('conversation_id', conversation_id), ('session_id', session_id),
                        ('turn_id', turn_id), ('extractor_version', extractor_version)]:
        token(value, name)
    validate_string(content, 'content')
    validate_string(actor, 'actor')
    if len(content) > 32768:
        raise ValueError('content must not exceed 32768 characters')
    if request_id is not None:
        token(request_id, 'request_id')
    if retention != 'durable':
        raise ValueError('source evidence supports durable retention only; expiring/erasing evidence requires a separately authorized policy')
    if observed_at is not None:
        try:
            if not isinstance(observed_at, str) or observed_at != observed_at.strip() or 'T' not in observed_at:
                raise ValueError()
            parsed = datetime.fromisoformat(observed_at.replace('Z', '+00:00'))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError('observed_at must be a valid timezone-aware ISO 8601 timestamp') from None
    if principal is not None:
        if principal.workspace != store.workspace:
            raise PermissionError('source evidence not available')
        actor = principal.agent + ':' + principal.deployment
    owner = actor_key(principal, actor)
    safe_metadata(conversation_id=conversation_id, session_id=session_id, turn_id=turn_id,
                  actor=actor, request_id=request_id, extractor_version=extractor_version,
                  namespace=store.namespace, workspace=store.workspace)
    redacted, secret = redact_secrets(content)
    payload = dict(namespace=store.namespace, workspace=store.workspace,
                   conversation_id=conversation_id, session_id=session_id, turn_id=turn_id,
                   actor=owner, observed_at=observed_at, retention=retention,
                   extractor_version=extractor_version)
    # Redaction always precedes persistence, including request/replay ledgers.
    with store.transaction() as db:
        existing = db.execute('SELECT * FROM source_turns WHERE namespace=? AND workspace=? AND conversation_id=? AND session_id=? AND turn_id=?',
                              (store.namespace, store.workspace, conversation_id, session_id, turn_id)).fetchone()
        from palimpsest.domains.review.capture_consent import inspect, reason, preflight_category, blocked
        policy = inspect(store, db, owner)
        # Historical receipt replay stays immutable; only NEW evidence is gated.
        # Denial creates neither a source row nor a content-bearing replay entry.
        if not existing:
            why = reason(policy, preflight_category(redacted))
            if why:
                return blocked(policy, why)
        # Existing receipts keep their original commitment and response forever.
        # Do not rewrite legacy SHA bindings or adopt receipt-less legacy rows.
        payload["content_hash"] = (content_hash(content) if existing and not existing["content_hash"].startswith("hmac-sha256-v1:")
                                   else content_commitment(store, content, secret or bool(existing)))
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        idem = store._check_idempotency(db, 'ingest_turn', payload, request_id)
        if existing:
            receipt = db.execute('SELECT * FROM source_turn_receipts WHERE source_turn_id=?', (existing['id'],)).fetchone()
            if receipt is None or receipt['payload_hash'] != digest or json.loads(receipt['actor_json']) != owner:
                raise IdempotencyConflict('source turn identity conflict (legacy evidence requires explicit reconciliation)')
            result = json.loads(receipt['receipt_json'])
            if isinstance(idem, dict):
                if idem != result:
                    raise IdempotencyConflict('source receipt replay mismatch')
            else:
                store._save_idempotent_result(db, request_id, 'ingest_turn', idem, result)
            return result
        if isinstance(idem, dict):
            raise IdempotencyConflict('source receipt not available')
        extracted = None if secret else extract_explicit(redacted)
        source_id = str(uuid.uuid4())
        candidate_id = str(uuid.uuid4()) if extracted else None
        status = 'rejected_secret' if secret else ('candidate' if extracted else 'ignored')
        observation = observed_at if observed_at is not None else store._now(db)
        db.execute('INSERT INTO source_turns(id,namespace,workspace,conversation_id,session_id,turn_id,actor,observed_at,content_hash,redacted_content,retention,extractor_version,status,redaction,candidate_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (source_id, store.namespace, store.workspace, conversation_id, session_id, turn_id, actor,
                    observation, payload['content_hash'], redacted, retention, extractor_version,
                    status, 'secret_detected' if secret else 'none', candidate_id))
        result = dict(source_turn_id=source_id, candidate_id=candidate_id, status=status,
                      receipt_version=RECEIPT_VERSION, evidence=dict(
                          namespace=store.namespace, workspace=store.workspace,
                          conversation_id=conversation_id, session_id=session_id, turn_id=turn_id,
                          actor=actor, observed_at=observation, content_hash=payload['content_hash'],
                          retention=retention, extractor_version=extractor_version,
                          redaction_policy=POLICY_VERSION,
                          redaction='secret_detected' if secret else 'none'))
        result['evidence']['consent'] = dict(policy_version=policy['policy_version'],
                                             version=policy['version'], source=policy['source'],
                                             explicit=policy['explicit'])
        if extracted:
            category = 'preference' if extracted['claim_type'] == 'preference' else 'general'
            agent = principal.agent if principal is not None else actor
            deployment = principal.deployment if principal is not None else ''
            provenance = json.dumps(dict(source_turn_id=source_id, conversation_id=conversation_id, turn_id=turn_id))
            db.execute('INSERT INTO semantic_candidates(id,namespace,workspace,content,source,category,agent,deployment,session,provenance,source_turn_id,claim_type,proposed_scope) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (candidate_id, store.namespace, store.workspace, extracted['claim'], 'turn:' + source_id,
                        category, agent, deployment, session_id, provenance, source_id, extracted['claim_type'], 'workspace'))
            # Stable metadata, not mutable candidate state or a copy of its text.
            result['candidate'] = dict(id=candidate_id, claim_type=extracted['claim_type'], status='pending')
            explanation = extracted['explanation']
            for span in explanation['spans']:
                span['source_turn_id'] = source_id
            explanation['span_coordinates'] = 'redacted_source_unicode_codepoints_half_open'
            explanation['source_extractor_version'] = extractor_version
            explanation['redaction_policy_version'] = POLICY_VERSION
            explanation['consent'] = result['evidence']['consent']
            result['candidate']['content_hash'] = content_hash(extracted['claim'])
            result['candidate']['explanation'] = explanation
        db.execute('INSERT INTO source_turn_receipts VALUES(?,?,?,?)',
                   (source_id, json.dumps(owner), digest, json.dumps(result, sort_keys=True)))
        store._save_idempotent_result(db, request_id, 'ingest_turn', idem, result)
        store.audit_event(request_id, actor, 'ingest_turn', source_id, 'ok',
                          details={'receipt_sha256': hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()})
        return result
