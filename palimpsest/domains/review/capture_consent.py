"""Actor-scoped capture policy; immutable events, no history migration or erasure.

Version zero is an inspectable compatibility policy, NOT an invented user grant.
Capture controls are distinct from stored preference facts and explicit manual
remember/correct/forget operations. A source receipt is evidence, not a grant.
"""
import json
import re

from contracts.operations import IdempotencyConflict
from palimpsest.redaction import safe_metadata
from palimpsest.domains.knowledge.source_turns import actor_key, token

VERSION = 'capture-consent-v1'


def initialize(store):
    with store._connection(write=True) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS capture_consent_events (
            namespace TEXT NOT NULL, workspace TEXT NOT NULL,
            actor_json TEXT NOT NULL, version INTEGER NOT NULL,
            policy_json TEXT NOT NULL,
            PRIMARY KEY(namespace,workspace,actor_json,version)
        );
        CREATE TRIGGER IF NOT EXISTS capture_consent_no_update
            BEFORE UPDATE ON capture_consent_events BEGIN
            SELECT RAISE(ABORT, 'consent events are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS capture_consent_no_delete
            BEFORE DELETE ON capture_consent_events BEGIN
            SELECT RAISE(ABORT, 'consent events are immutable'); END;
        CREATE TRIGGER IF NOT EXISTS capture_consent_no_replace
            BEFORE INSERT ON capture_consent_events WHEN EXISTS (
                SELECT 1 FROM capture_consent_events WHERE namespace=NEW.namespace
                AND workspace=NEW.workspace AND actor_json=NEW.actor_json AND version=NEW.version)
            BEGIN SELECT RAISE(ABORT, 'consent events are immutable'); END;
        """)


def owner_key(store, principal=None, actor='anonymous'):
    if principal is not None and principal.workspace != store.workspace:
        raise PermissionError('capture scope not available')
    return actor_key(principal, actor)


def inspect(store, db, owner):
    row = db.execute('SELECT policy_json FROM capture_consent_events WHERE namespace=? AND workspace=? AND actor_json=? ORDER BY version DESC LIMIT 1',
                     (store.namespace, store.workspace, json.dumps(owner))).fetchone()
    if row:
        return json.loads(row[0])
    return dict(policy_version=VERSION, version=0, explicit=False,
                namespace=store.namespace, workspace=store.workspace, actor=owner,
                source='legacy-explicit-capture-v1', state='active', denied_categories=[],
                retention='durable', existing_history='retain', history_action='none', recorded_at=None)


def set_policy(store, state, denied_categories, retention, existing_history,
               source, expected_version, principal=None):
    if state not in ('active', 'paused', 'revoked'):
        raise ValueError('invalid capture state')
    if retention not in ('durable', 'no_capture'):
        raise ValueError('capture retention must be durable or no_capture; expiry requires separate authorization')
    if existing_history not in ('retain', 'separate_erasure'):
        raise ValueError('existing history must be retained or separately authorized for erasure')
    if (not isinstance(denied_categories, list) or len(denied_categories) > 64
            or any(not isinstance(c, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', c) for c in denied_categories)):
        raise ValueError('denied_categories must be a list of category tokens')
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError('expected_version must be a nonnegative integer')
    token(source, 'source')
    safe_metadata(source=source)
    owner = owner_key(store, principal)
    with store.transaction() as db:
        previous = inspect(store, db, owner)
        if previous['version'] != expected_version:
            raise IdempotencyConflict('capture consent version conflict; inspect current policy')
        result = dict(policy_version=VERSION, version=expected_version + 1, explicit=True,
                      namespace=store.namespace, workspace=store.workspace, actor=owner,
                      source=source, state=state, denied_categories=sorted(set(denied_categories)),
                      retention=retention, existing_history=existing_history,
                      history_action='none' if existing_history == 'retain' else 'none_separate_authorization_required',
                      recorded_at=store._now(db))
        db.execute('INSERT INTO capture_consent_events VALUES(?,?,?,?,?)',
                   (store.namespace, store.workspace, json.dumps(owner), result['version'], json.dumps(result, sort_keys=True)))
        store.audit_event(None, json.dumps(owner), 'capture_consent_set', VERSION, 'ok',
                          details={'version': result['version'], 'state': state, 'source': source})
        return result


def reason(policy, category=None, unclassified=False):
    if policy['state'] == 'revoked':
        return 'consent_revoked'
    if policy['state'] == 'paused':
        return 'capture_paused'
    if policy['retention'] == 'no_capture':
        return 'retention_no_capture'
    if policy['denied_categories'] and (unclassified or category in policy['denied_categories']):
        return 'category_denied'
    return None


def preflight_category(text):
    # Same coarse categories as explicit-v1. No claim extraction or provider
    # calls: deny before extraction. Corrections are general, not preferences.
    if re.match(r'^\s*(?:please\s+|always\s+)?correct\b', text, re.I):
        return 'general'
    return 'preference' if re.search(r'\b(?:my\s+preference|prefer)\b', text, re.I) or re.match(r'^\s*preference\s+is\b', text, re.I) else 'general'


def blocked(policy, why):
    return dict(status='blocked', reason=why, consent_version=policy['version'],
                policy_version=VERSION, source_turn_id=None, candidate_id=None)


def require_candidate(store, db, row, category=None):
    # Always use the immutable receipt's owner, never a worker's principal or
    # caller-supplied category/agent. Legacy unreceipted source evidence fails shut.
    source_id = row['source_turn_id']
    if 'id' in row.keys():
        # Retry and workers need the same reverse evidence fence as approval.
        # Mutable owner/source fields cannot detach a capture from revocation.
        original = db.execute('SELECT id FROM source_turns WHERE candidate_id=?', (row['id'],)).fetchone()
        if original is not None and original['id'] != source_id:
            raise PermissionError('candidate evidence not available')
    if source_id:
        receipt = db.execute('SELECT r.actor_json,s.redacted_content,s.extractor_version FROM source_turn_receipts r JOIN source_turns s ON s.id=r.source_turn_id WHERE s.id=? AND s.namespace=? AND s.workspace=?',
                             (source_id, store.namespace, store.workspace)).fetchone()
        if receipt is None:
            raise PermissionError('source consent not available')
        owner = json.loads(receipt[0])
    else:
        owner = ['principal', row['agent'], row['deployment'], store.workspace] if row['agent'] is not None and row['deployment'] is not None else ['direct', row['agent'] or 'anonymous']
    policy = inspect(store, db, owner)
    # Imported conversation turns (native session-handoff imports and the
    # retired OpenMemory converter's historical rows) are unclassified content.
    why = reason(policy, row['category'],
                 unclassified=isinstance(row['source'], str) and row['source'].startswith(('openmemory:', 'session-handoff:'))) or reason(policy, category)
    if source_id:
        # A new caller label cannot declassify captured preference evidence.
        # Non-deterministic extractors have unclassified output: deny conservatively.
        why = why or reason(policy, preflight_category(receipt['redacted_content']),
                            unclassified=receipt['extractor_version'].startswith('mem0ai-'))
    if why:
        raise PermissionError(why)
    return policy


def require_id(store, db, ident, category=None):
    row = db.execute('SELECT * FROM semantic_candidates WHERE id=? AND namespace=? AND workspace=?',
                     (ident, store.namespace, store.workspace)).fetchone()
    if row is None:
        raise KeyError('candidate not found')
    return require_candidate(store, db, row, category)
