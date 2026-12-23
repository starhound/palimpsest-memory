"""Native session handoff: explicit, versioned, hash-validated JSON documents.

Replaces the OpenMemory harness converter.  A handoff document is produced from
an existing Palimpsest session (working-memory items and pins) and can be
imported into another scope either as a new session or as reviewable
candidates.  Nothing here runs a subprocess, reads a client's home directory or
writes to an agent harness.  Scope, version and content hash are validated
before any write, and imports never create durable facts.

Trust model (recorded, not implied):

* The document SHA-256 is an *integrity* check: it detects corruption and
  tampering of a document the caller already holds.  It is not authentication.
  Anyone can mint a well-formed document with a valid hash, so an import is
  trusted exactly as much as the caller presenting it and never more.
* ``allow_foreign_scope`` only relaxes the check that the document's declared
  scope equals the importing store's scope.  Everything is still written into
  the importing store's own namespace/workspace under the caller's principal;
  the flag can never select, widen or elevate the target scope.
* A session identifier is a global key in the sessions table.  An import never
  adopts or reopens a session owned by another scope.
"""
import hashlib
import json
import re
from collections import deque
from typing import Any, Dict, Optional

HANDOFF_FORMAT = 'palimpsest-session-handoff'
HANDOFF_VERSION = 1
MAX_DOCUMENT_BYTES = 262144
MAX_ITEMS = 1000
MAX_ITEM_BYTES = 32768
_SESSION_ID = re.compile(r'[A-Za-z0-9_.:-]{1,100}')
_ENVELOPE_KEYS = {'format', 'version', 'scope', 'session', 'items'}
_SCOPE_KEYS = {'namespace', 'workspace'}
_SESSION_KEYS = {'session_id', 'status', 'created_at', 'closed_at'}
_ITEM_KEYS = {'seq', 'content', 'source', 'created_at', 'pinned'}


class HandoffError(ValueError):
    code = 'invalid_handoff'


def _canonical(body: Dict[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def _digest(body: Dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(body)).hexdigest()


def _refuse_duplicate_keys(pairs):
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise HandoffError('handoff document contains duplicate keys')
    return dict(pairs)


def _refuse_nonfinite_constant(value):
    raise HandoffError('handoff document contains a non-finite number')


def _check_session_id(session_id):
    if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
        raise HandoffError('invalid session identifier')
    return session_id




def _bounded_text(value, maximum, field):
    if (not isinstance(value, str) or not value.strip() or len(value) > maximum
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise HandoffError('invalid handoff ' + field)


def _session_state(session):
    from palimpsest.domains.retrieval.freshness import FreshnessPolicy
    created = FreshnessPolicy._timestamp(session.get('created_at'))
    closed = FreshnessPolicy._timestamp(session.get('closed_at'))
    if (created is None or session.get('status') not in ('open', 'closed')
            or (session['status'] == 'open' and session['closed_at'] is not None)
            or (session['status'] == 'closed' and (closed is None or closed < created))):
        raise HandoffError('invalid handoff session state or timestamps')


def _owned_session(store, db, session_id):
    """Return the sessions row for this id if it belongs to this store's scope.

    Returns None when no session has the id; raises when a session with the id
    exists in a different namespace/workspace (never adopt or reopen it).
    """
    row = db.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
    if row is None:
        return None
    if (row['namespace'], row['workspace']) != (store.namespace, store.workspace):
        raise PermissionError('session not available in this scope')
    return dict(row)


def _import_preview_snapshot(store, db, body, target, import_as_candidates,
                             allow_foreign_scope, principal, request_id):
    """Build the no-write mapping receipt from one already-open DB snapshot.

    A session id is global. Only count a target row after proving its scope is
    this store's; the preview must not reveal that another scope owns it.
    """
    from palimpsest.domains.review.capture_consent import inspect, owner_key, reason

    source_scope = body['scope']
    source_session = body['session']['session_id']
    document_hash = _digest(body)
    owner = owner_key(store, principal)
    actor = [getattr(principal, 'agent', None), getattr(principal, 'deployment', None)]
    has_consent_table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='capture_consent_events'"
    ).fetchone() is not None
    if has_consent_table:
        policy = inspect(store, db, owner)
    else:
        # Consent initialization is a write and previews must not bootstrap
        # optional extension tables on a fresh destination database.
        policy = dict(policy_version='capture-consent-v1', version=0, explicit=False,
                      namespace=store.namespace, workspace=store.workspace, actor=owner,
                      source='legacy-explicit-capture-v1', state='active', denied_categories=[],
                      retention='durable', existing_history='retain', history_action='none', recorded_at=None)
    consent_reason = reason(policy, 'session_turn', unclassified=True) if import_as_candidates else None
    has_sessions = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
    ).fetchone() is not None
    own_session = db.execute(
        'SELECT id,status FROM sessions WHERE id=? AND namespace=? AND workspace=?',
        (target, store.namespace, store.workspace),
    ).fetchone() if has_sessions else None
    target_session_status = own_session['status'] if own_session else None
    target_session_count_truncated = False
    pins_count_truncated = False
    candidate_count_truncated = False
    bounded_target_rows = []
    if own_session:
        has_working_memory = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='working_memory'"
        ).fetchone() is not None
        has_memories = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone() is not None
        # working_memory_add applies its cap to every physical reference, even
        # when the referenced memory has since been forgotten. Read bounded
        # physical order and status so the projection follows the real queue;
        # never read deleted content into the preview.
        target_rows = db.execute(
            "SELECT w.seq,m.status,"
            "CASE WHEN m.status='active' THEN m.content ELSE NULL END AS content "
            "FROM working_memory w JOIN memories m ON m.id=w.memory_id "
            "WHERE w.session_id=? AND m.namespace=? AND m.workspace=? "
            "ORDER BY w.seq LIMIT ?",
            (target, store.namespace, store.workspace, MAX_ITEMS + 1),
        ).fetchall() if has_working_memory and has_memories else []
        bounded_target_rows = target_rows[:MAX_ITEMS]
        active_target_rows = [
            row for row in bounded_target_rows if row['status'] == 'active'
        ]
        existing_contents = {
            row['content'] for row in active_target_rows if row['content'] is not None
        }
        target_session_count_truncated = len(target_rows) > MAX_ITEMS
        has_pins = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_pins'"
        ).fetchone() is not None
        pin_rows = db.execute(
            'SELECT p.content FROM session_pins p JOIN sessions s ON s.id=p.session_id '
            'WHERE p.session_id=? AND s.namespace=? AND s.workspace=? LIMIT ?',
            (target, store.namespace, store.workspace, MAX_ITEMS + 1),
        ).fetchall() if has_pins else []
        existing_contents.update(row[0] for row in pin_rows[:MAX_ITEMS])
        pins_count_truncated = len(pin_rows) > MAX_ITEMS
        # session_pin also creates a working-memory row, so pins are counted in
        # the bounded working-memory total and only unioned for conflict checks.
        target_session_count = len(active_target_rows)
    else:
        target_session_count = 0
        existing_contents = set()
    incoming_contents = {item['content'] for item in body['items']}
    session_conflicts = len(incoming_contents & existing_contents) if not import_as_candidates else 0

    projected_expired = None
    projected_retained = None
    retention_effect_known = import_as_candidates or not target_session_count_truncated
    if import_as_candidates:
        projected_expired = 0
        projected_retained = None if target_session_count_truncated else target_session_count
    elif retention_effect_known:
        # The real cap is over physical refs, not active items. Preserve each
        # bounded row's active bit so forgotten refs consume capacity without
        # contributing to active-item counts. Store.forget leaves those refs
        # behind until a later working-memory cap evicts them.
        projected_refs = deque(row['status'] == 'active' for row in bounded_target_rows)
        projected_expired = 0
        ordinary_limit = max(20, min(1000, len(body['items'])))
        for item in body['items']:
            limit = 1000 if item['pinned'] else ordinary_limit
            projected_refs.append(True)
            expired_refs = max(0, len(projected_refs) - limit)
            for _ in range(expired_refs):
                projected_expired += projected_refs.popleft()
        projected_retained = sum(projected_refs)

    origin = f'session-handoff:{source_scope["namespace"]}/{source_scope["workspace"]}:{source_session}'
    has_candidates = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='semantic_candidates'"
    ).fetchone() is not None
    candidate_rows = db.execute(
        'SELECT provenance FROM semantic_candidates WHERE namespace=? AND workspace=? AND agent IS ? AND deployment IS ? AND source=? LIMIT ?',
        (store.namespace, store.workspace, actor[0], actor[1], origin, MAX_ITEMS + 1),
    ).fetchall() if import_as_candidates and has_candidates else []
    target_candidate_count = 0
    for row in candidate_rows:
        try:
            provenance = json.loads(row['provenance'] or '{}')
        except (TypeError, ValueError):
            continue
        if provenance.get('document_sha256') == document_hash:
            target_candidate_count += 1
    target_candidate_count = min(target_candidate_count, MAX_ITEMS)
    candidate_count_truncated = len(candidate_rows) > MAX_ITEMS

    # A v1 handoff document carries only the exported items, not the source
    # session's total. It can prove the import plan includes every supplied
    # item, but cannot prove the source export itself was complete.
    retention_truncated = None if not retention_effect_known else projected_expired > 0
    preview_inputs = {
        'document_sha256': document_hash,
        'target_scope': {'namespace': store.namespace, 'workspace': store.workspace},
        'target_session_id': target,
        'mode': 'candidates' if import_as_candidates else 'session',
        'allow_foreign_scope': allow_foreign_scope,
        'actor': owner,
        'request_id': request_id,
        'consent_version': policy['version'],
        'consent_state': policy['state'],
        'consent_reason': consent_reason,
        'target_owned_session_item_count': target_session_count,
        'target_session_status': target_session_status,
        'target_owned_candidate_count': target_candidate_count,
        'target_counts_truncated': target_session_count_truncated or pins_count_truncated or candidate_count_truncated,
        'target_session_count_truncated': target_session_count_truncated,
        'candidate_count_truncated': candidate_count_truncated,
        'conflict_count': session_conflicts,
        'input_item_count': len(body['items']),
        'projected_working_items_expired': projected_expired,
        'projected_retained_working_items': projected_retained,
        'retention_effect_known': retention_effect_known,
        'truncated': retention_truncated,
    }
    preview_sha256 = hashlib.sha256(_canonical(preview_inputs)).hexdigest()
    return {
        'status': 'blocked' if consent_reason else 'ready',
        'mode': preview_inputs['mode'],
        'source_scope': dict(source_scope),
        'target_scope': preview_inputs['target_scope'],
        'target_session_id': target,
        'document_sha256': document_hash,
        'source_item_count': len(body['items']),
        'target_owned_session_item_count': target_session_count,
        'target_session_status': target_session_status,
        'target_owned_candidate_count': target_candidate_count,
        'target_counts_truncated': target_session_count_truncated or pins_count_truncated or candidate_count_truncated,
        'target_session_count_truncated': target_session_count_truncated,
        'candidate_count_truncated': candidate_count_truncated,
        'conflict_count': session_conflicts,
        'truncated': retention_truncated,
        'projected_working_items_expired': projected_expired,
        'projected_retained_working_items': projected_retained,
        'retention_effect_known': retention_effect_known,
        'source_truncation': 'unknown',
        'required_consent': {
            'required': import_as_candidates,
            'version': policy['version'],
            'policy_version': policy['policy_version'],
            'state': policy['state'],
            'explicit': policy['explicit'],
            'reason': consent_reason,
        },
        'consent_version': policy['version'],
        'preview_sha256': preview_sha256,
        'writes': 0,
    }


def _assert_preview_current(expected, snapshot):
    if expected is None:
        return
    if not isinstance(expected, str) or not re.fullmatch(r'[a-f0-9]{64}', expected):
        raise ValueError('expected_preview_sha256 must be a lowercase SHA-256 digest')
    if expected != snapshot['preview_sha256']:
        raise HandoffError('session import preview is stale; preview the current inputs again')


def session_import_preview(store, document, session_id: Optional[str] = None,
                           import_as_candidates: bool = False, allow_foreign_scope: bool = False,
                           principal=None, request_id: Optional[str] = None, **_ignored) -> Dict[str, Any]:
    """Return a consent-aware import mapping without creating or auditing rows."""
    if not isinstance(import_as_candidates, bool) or not isinstance(allow_foreign_scope, bool):
        raise ValueError('import flags must be booleans')
    if request_id is not None and (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200
                                   or any(ord(c) < 32 or ord(c) == 127 for c in request_id)):
        raise ValueError('request_id must be nonempty text')
    if principal is not None and principal.workspace != store.workspace:
        raise PermissionError('handoff scope not available')
    expected = None if allow_foreign_scope else {'namespace': store.namespace, 'workspace': store.workspace}
    body = validate_document(document, expected_scope=expected)
    target = _check_session_id(session_id) if session_id is not None else body['session']['session_id']
    # This is deliberately a plain validated read. In particular, do not call
    # transaction(), Store initializers, or audit helpers from a preview.
    with store._connection() as db:
        return _import_preview_snapshot(store, db, body, target, import_as_candidates,
                                        allow_foreign_scope, principal, request_id)


def session_export(store, session_id: str, limit: int = 200, **_ignored) -> Dict[str, Any]:
    """Serialize one scoped session into a self-describing handoff document."""
    _check_session_id(session_id)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_ITEMS:
        raise ValueError(f'limit must be an integer between 1 and {MAX_ITEMS}')
    sessions = store.session_list(limit=1000, session_id=session_id)
    if not sessions:
        raise KeyError('session not found')
    session = sessions[0]
    items = store.session_get(session_id, limit=limit)
    with store._connection() as db:
        available = db.execute(
            "SELECT count(*) FROM working_memory w JOIN memories m ON m.id=w.memory_id "
            "WHERE w.session_id=? AND m.namespace=? AND m.workspace=? AND m.status='active'",
            (session_id, store.namespace, store.workspace)).fetchone()[0]
        # session_pins carries no scope column; bind the pins to the sessions
        # row that session_list already proved belongs to this scope.
        pins = {row[0] for row in db.execute(
            'SELECT p.content FROM session_pins p JOIN sessions s ON s.id=p.session_id '
            'WHERE p.session_id=? AND s.namespace=? AND s.workspace=?', (session_id, store.namespace, store.workspace))}
    body = {
        'format': HANDOFF_FORMAT, 'version': HANDOFF_VERSION,
        'scope': {'namespace': store.namespace, 'workspace': store.workspace},
        'session': {'session_id': session_id, 'status': session.get('status'),
                    'created_at': session.get('created_at'), 'closed_at': session.get('closed_at')},
        'items': [{'seq': index, 'content': row['content'], 'source': row.get('source') or 'session',
                   'created_at': row.get('created_at'), 'pinned': row['content'] in pins}
                  for index, row in enumerate(items, 1)],
    }
    document = dict(body, sha256=_digest(body))
    encoded = _canonical(document)
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise HandoffError(f'handoff document exceeds {MAX_DOCUMENT_BYTES} bytes; lower the limit')
    return {'status': 'ok', 'document': document, 'item_count': len(body['items']), 'bytes': len(encoded),
            'durable_facts_created': 0, 'harness_writes': 0,
            'available_item_count': available, 'truncated': available > len(items)}


def validate_document(document: Any, *, expected_scope: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Structural, version, hash and bound validation. Returns the parsed body."""
    if isinstance(document, (bytes, bytearray)):
        if len(document) > MAX_DOCUMENT_BYTES:
            raise HandoffError("handoff document exceeds byte limit")
        try:
            document = document.decode('utf-8')
        except UnicodeDecodeError:
            raise HandoffError('handoff document is not valid UTF-8') from None
    if isinstance(document, str):
        try:
            size = len(document.encode('utf-8'))
        except UnicodeEncodeError:
            raise HandoffError('handoff document contains text that cannot be encoded as UTF-8') from None
        if size > MAX_DOCUMENT_BYTES:
            raise HandoffError(f'handoff document exceeds {MAX_DOCUMENT_BYTES} bytes')
        try:
            document = json.loads(document, object_pairs_hook=_refuse_duplicate_keys,
                                  parse_constant=_refuse_nonfinite_constant)
        except HandoffError:
            raise
        except (ValueError, RecursionError):
            raise HandoffError('handoff document is not valid JSON') from None
    if not isinstance(document, dict):
        raise HandoffError('handoff document must be an object')
    try:
        encoded_size = len(json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise HandoffError("handoff document contains invalid encoded data") from None
    if encoded_size > MAX_DOCUMENT_BYTES:
        raise HandoffError(f'handoff document exceeds {MAX_DOCUMENT_BYTES} bytes')
    if document.get('format') != HANDOFF_FORMAT:
        raise HandoffError('unsupported handoff format')
    version = document.get('version')
    if not isinstance(version, int) or isinstance(version, bool) or version != HANDOFF_VERSION:
        raise HandoffError(f'unsupported handoff version; expected {HANDOFF_VERSION}')
    declared = document.get('sha256')
    body = {k: v for k, v in document.items() if k != 'sha256'}
    try:
        actual_digest = _digest(body)
    except UnicodeEncodeError:
        raise HandoffError('handoff document contains text that cannot be encoded as UTF-8') from None
    if not isinstance(declared, str) or declared != actual_digest:
        raise HandoffError('handoff document hash mismatch')
    if set(body) != _ENVELOPE_KEYS:
        raise HandoffError('handoff document fields do not match the v1 format')
    scope = body.get('scope')
    if not isinstance(scope, dict) or set(scope) != _SCOPE_KEYS:
        raise HandoffError('handoff scope fields do not match the v1 format')
    if not isinstance(scope.get('namespace'), str) or not isinstance(scope.get('workspace'), str):
        raise HandoffError('handoff document scope is missing')
    _bounded_text(scope['namespace'], 200, 'namespace')
    _bounded_text(scope['workspace'], 200, 'workspace')
    if expected_scope is not None and (scope['namespace'], scope['workspace']) != (expected_scope['namespace'], expected_scope['workspace']):
        raise HandoffError('handoff document scope does not match this store; pass allow_foreign_scope=True to import across scopes')
    session = body.get('session')
    if not isinstance(session, dict) or set(session) != _SESSION_KEYS:
        raise HandoffError('handoff session fields do not match the v1 format')
    _check_session_id(session.get('session_id'))
    _session_state(session)
    items = body.get('items')
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise HandoffError(f'handoff items must be a list of at most {MAX_ITEMS}')
    for position, item in enumerate(items, 1):
        if not isinstance(item, dict) or set(item) != _ITEM_KEYS:
            raise HandoffError('handoff item fields do not match the v1 format')
        if not isinstance(item['seq'], int) or isinstance(item['seq'], bool) or item['seq'] != position:
            raise HandoffError('handoff item seq must be ordered positive unique integers starting at 1')
        if not isinstance(item['content'], str) or not item['content'].strip():
            raise HandoffError('handoff item content must be nonempty text')
        if len(item['content'].encode('utf-8')) > MAX_ITEM_BYTES:
            raise HandoffError(f'handoff item exceeds {MAX_ITEM_BYTES} bytes')
        _bounded_text(item['source'], 4096, 'source')
        if not isinstance(item['source'], str):
            raise HandoffError('handoff item source must be text')
        if not isinstance(item['pinned'], bool):
            raise HandoffError('handoff item pinned must be a boolean')
    return body


def session_import(store, document: Any, session_id: Optional[str] = None, import_as_candidates: bool = False,
                   allow_foreign_scope: bool = False, principal=None, request_id: Optional[str] = None,
                   expected_preview_sha256: Optional[str] = None,
                   **_ignored) -> Dict[str, Any]:
    """Import a validated handoff into this store.

    Default: recreate the items as a new (or named) working session. With
    import_as_candidates the items become reviewable proposals subject to the
    capture-consent policy; they are never promoted to durable facts here.

    Either mode runs as one Store transaction: a late failure leaves nothing
    behind.  Re-importing the exact same document into the same target is a
    replay (no duplicate items); the same request_id with a different document
    or target is an idempotency conflict.
    """
    if not isinstance(import_as_candidates, bool) or not isinstance(allow_foreign_scope, bool):
        raise ValueError('import flags must be booleans')
    if request_id is not None and (not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200
                                   or any(ord(c) < 32 or ord(c) == 127 for c in request_id)):
        raise ValueError('request_id must be nonempty text')
    if expected_preview_sha256 is not None and (not isinstance(expected_preview_sha256, str)
                                                or not re.fullmatch(r'[a-f0-9]{64}', expected_preview_sha256)):
        raise ValueError('expected_preview_sha256 must be a lowercase SHA-256 digest')
    if principal is not None and principal.workspace != store.workspace:
        raise PermissionError('handoff scope not available')
    expected = None if allow_foreign_scope else {'namespace': store.namespace, 'workspace': store.workspace}
    body = validate_document(document, expected_scope=expected)
    source_session = body['session']['session_id']
    source_scope = body['scope']
    target = _check_session_id(session_id) if session_id is not None else source_session
    document_hash = _digest(body)
    origin = f'session-handoff:{source_scope["namespace"]}/{source_scope["workspace"]}:{source_session}'
    actor = [getattr(principal, 'agent', None), getattr(principal, 'deployment', None)]
    response = {'status': 'ok', 'source_session_id': source_session, 'source_scope': source_scope,
                'document_sha256': document_hash, 'durable_facts_created': 0, 'harness_writes': 0,
                'integrity': 'sha256-document-hash; not authentication', 'replayed': False}

    if import_as_candidates:
        from palimpsest.domains.review.capture_consent import blocked, inspect, owner_key, reason
        owner = owner_key(store, principal)
        with store.transaction() as db:
            policy = inspect(store, db, owner)
            why = reason(policy, 'session_turn', unclassified=True)
            if why:
                return blocked(policy, why)
            payload = {'mode': 'candidates', 'namespace': store.namespace,
                       'workspace': store.workspace, 'actor': actor,
                       'target': target, 'document_sha256': document_hash}
            idem = store._check_idempotency(db, 'session_import', payload, request_id)
            if isinstance(idem, dict):
                return dict(idem, replayed=True)
            if expected_preview_sha256 is not None:
                snapshot = _import_preview_snapshot(store, db, body, target, True,
                                                     allow_foreign_scope, principal, request_id)
                _assert_preview_current(expected_preview_sha256, snapshot)
            provenance = json.dumps({'format': HANDOFF_FORMAT, 'version': HANDOFF_VERSION, 'source_scope': source_scope,
                                     'source_session_id': source_session, 'document_sha256': document_hash}, sort_keys=True)
            created = []
            for index, item in enumerate(body['items'], 1):
                # Replay key is scoped to the importing actor so one actor's import
                # cannot adopt another's, and re-importing the same document is a no-op.
                key = hashlib.sha256(json.dumps([store.namespace, store.workspace, actor[0], actor[1],
                                                 document_hash, index]).encode()).hexdigest()
                created.append(store.candidate_enqueue(
                    content=item['content'], source=origin, category='session_turn',
                    agent=actor[0], deployment=actor[1],
                    provenance=provenance, request_id=key))
            result = dict(response, mode='candidates', candidates_enqueued=len(created),
                          candidate_ids=[c['id'] for c in created if isinstance(c, dict) and c.get('id')])
            store._save_idempotent_result(db, request_id, 'session_import', idem, result)
            return result

    payload = {'mode': 'session', 'namespace': store.namespace, 'workspace': store.workspace,
               'target': target, 'document_sha256': document_hash}
    # The derived key makes "same document into the same target" a replay even
    # without a caller request_id; an explicit request_id is honoured as well.
    derived_key = 'session-handoff:' + hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    with store.transaction() as db:
        idem_derived = store._check_idempotency(db, 'session_import', payload, derived_key)
        idem_request = store._check_idempotency(db, 'session_import', payload, request_id) if request_id else None
        if isinstance(idem_derived, dict) or isinstance(idem_request, dict):
            result = idem_derived if isinstance(idem_derived, dict) else idem_request
            if request_id and not isinstance(idem_request, dict):
                store._save_idempotent_result(db, request_id, 'session_import', idem_request, result)
            return dict(result, replayed=True)
        if expected_preview_sha256 is not None:
            snapshot = _import_preview_snapshot(store, db, body, target, False,
                                                 allow_foreign_scope, principal, request_id)
            _assert_preview_current(expected_preview_sha256, snapshot)
        # Never reopen/adopt a session row owned by another scope (sessions.id is global).
        _owned_session(store, db, target)
        store.session_open(target)
        added = 0
        for item in body['items']:
            if item.get('pinned') is True:
                store.session_pin(target, item['content'])
            else:
                store.session_put(session_id=target, content=item['content'], source=item.get('source') or origin,
                                  limit=max(20, min(1000, len(body['items']))))
            added += 1
        result = dict(response, mode='session', session_id=target, items_imported=added)
        store._save_idempotent_result(db, derived_key, 'session_import', idem_derived, result)
        if request_id:
            store._save_idempotent_result(db, request_id, 'session_import', idem_request, result)
        return result
