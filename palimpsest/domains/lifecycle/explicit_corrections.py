"""Narrow explicit correction requests over immutable captured evidence.

No fuzzy search, model calls, candidate promotion, or implicit confirmation.
Only whole-turn `correct memory "exact old text" to "new text"` and
`correct memory <stable-id> to "new text"` are supported (optional `please`).
Quoted values are literal untrusted data; escaping and multiline are unsupported.
"""
import hashlib
import json
import re

from contracts.operations import IdempotencyConflict
from palimpsest.domains.knowledge.source_turns import actor_key, approval_evidence, authorize, token
from palimpsest.domains.review.capture_consent import inspect, reason, require_id
from palimpsest.retrieval import support_decision
from palimpsest.redaction import safe_metadata

VERSION = 'explicit-correction-v1'
FRAME = re.compile(r'(?:please )?correct memory (?:"(?P<old>[^"\r\n]+)"|(?P<id>[A-Za-z0-9][A-Za-z0-9_-]{0,511})) to "(?P<new>[^"\r\n]+)"[.]?', re.I)


def request(store, source_turn_id, target_id=None, confirmed=False, review_hash=None,
            request_id=None, principal=None):
    token(source_turn_id, 'source_turn_id')
    for name, value in [('target_id', target_id), ('request_id', request_id), ('review_hash', review_hash)]:
        if value is not None:
            token(value, name)
    if type(confirmed) is not bool:
        raise ValueError('confirmed must be a boolean')
    safe_metadata(source_turn_id=source_turn_id, target_id=target_id,
                  review_hash=review_hash, request_id=request_id)
    if principal is not None and hasattr(principal, 'role'):
        from palimpsest.domains.storage.security import CredentialRegistry
        CredentialRegistry.require(principal, 'read-write', store.workspace)
    with (store.transaction() if confirmed else store._connection()) as db:
        authorize(store, db, source_turn_id, principal)
        source = db.execute('SELECT s.*,r.actor_json,r.receipt_json FROM source_turns s JOIN source_turn_receipts r ON r.source_turn_id=s.id WHERE s.id=? AND s.namespace=? AND s.workspace=?',
                            (source_turn_id, store.namespace, store.workspace)).fetchone()
        if source is None:
            raise PermissionError('source evidence not available')
        unsupported = dict(status='unsupported', reason='unsupported_explicit_correction',
                           policy_version=VERSION, message='Use: correct memory <stable-ID> to "replacement", or quote the exact old text in place of the ID. No change made.')
        if source['redaction'] != 'none':
            return unsupported
        frame = FRAME.fullmatch(source['redacted_content'])
        if frame is None or not frame['new'].strip():
            return unsupported
        receipt = json.loads(source['receipt_json'])
        candidate_id = source['candidate_id']
        if not candidate_id or receipt.get('candidate_id') != candidate_id:
            raise PermissionError('correction evidence not available')
        candidate, evidence = approval_evidence(store, db, candidate_id, principal)
        if candidate['claim_type'] != 'correction' or candidate['status'] != 'pending':
            raise PermissionError('correction evidence not available')
        require_id(store, db, candidate_id)
        owner = json.loads(source['actor_json'])
        policy = inspect(store, db, owner)
        # Bind keys before looking at active-leaf selection so genuine replays
        # still work after supersession. Reauthorize both source and target first.
        payload = dict(policy_version=VERSION, namespace=store.namespace, workspace=store.workspace,
                       actor=actor_key(principal), source_actor=owner, source_turn_id=source_turn_id,
                       target_id=target_id, review_hash=review_hash, confirmed=confirmed)
        if target_id:
            try:
                store._get(db, target_id, owning=True, principal=principal)
            except ValueError:
                return dict(status='needs_target', choices=[], policy_version=VERSION,
                            message='Choose an available stable memory ID. No change made.')
        idem = store._check_idempotency(db, 'correction_request', payload, request_id) if confirmed else None
        if isinstance(idem, dict):
            # A changed category policy must not be bypassed by cached approval.
            why = reason(policy, store._get(db, target_id, principal=principal)['category'])
            if why:
                raise PermissionError(why)
            return idem
        # Exact content equality, never ranked/semantic search. Resolve every
        # matching accessible leaf; a LIMIT cannot manufacture uniqueness.
        selector, value = ('id', frame['id']) if frame['id'] else ('content', frame['old'])
        ids = db.execute('SELECT id FROM memories WHERE namespace=? AND workspace=? AND ' + selector + '=? AND status=\'active\' AND superseded_by IS NULL ORDER BY id',
                         (store.namespace, store.workspace, value)).fetchall()
        matches = []
        for row in ids:
            try:
                parent = store._get(db, row['id'], owning=True, principal=principal)
            except ValueError:
                continue
            if target_id and parent['id'] != target_id:
                continue
            if (not support_decision(parent, threshold=store.support_threshold).supported
                    or parent['source'] == 'canary'
                    or (parent['memory_type'] == 'preference' and parent['preference_state'] != 'active')):
                continue
            matches.append(parent)
        if len(matches) != 1:
            return dict(status='needs_target', choices=[{'id': p['id']} for p in matches],
                        policy_version=VERSION, message='Choose a stable memory ID; zero or multiple targets matched. No change made.')
        parent = matches[0]
        why = reason(policy, parent['category'])
        if why:
            raise PermissionError(why)
        review = dict(policy_version=VERSION, source_turn_id=source_turn_id, target_id=parent['id'],
                      old_content=parent['content'], new_content=frame['new'],
                      source='turn:' + source_turn_id)
        # Bind the full current leaf, scope, actor, and policy version to review.
        digest = hashlib.sha256(json.dumps(dict(review=review, parent=parent, actor=actor_key(principal),
                                               namespace=store.namespace, workspace=store.workspace,
                                               consent_version=policy['version']), sort_keys=True).encode()).hexdigest()
        if not confirmed:
            return dict(review, status='review_required', review_hash=digest,
                        message='Review this exact change; confirmation requires target_id, review_hash, and a unique request_id.')
        if not target_id or not review_hash or not request_id:
            raise ValueError('confirmation requires target_id, review_hash and request_id from explicit review')
        if review_hash != digest:
            raise IdempotencyConflict('correction review changed; review again')
        memory = store.correct(parent['id'], frame['new'], review['source'], principal=principal,
                               event_request_id=request_id)
        result = dict(status='corrected', policy_version=VERSION, source_turn_id=source_turn_id,
                      target_id=parent['id'], review_hash=digest, memory=memory)
        store._save_idempotent_result(db, request_id, 'correction_request', idem, result)
        store.audit_event(request_id, json.dumps(owner), 'correction_request', memory['id'], 'ok',
                          details={'review_hash': digest, 'source_turn_id': source_turn_id})
        return result


BATCH_ITEM = re.compile(
    r'(?P<id>[A-Za-z0-9][A-Za-z0-9_-]{0,511}) to "(?P<new>[^"\r\n]+)"', re.I
)
MAX_BATCH_ITEMS = 20


def _batch_frame(content):
    text = content.strip()
    if text.endswith("."):
        text = text[:-1].rstrip()
    prefix = re.match(r'(?:please )?correct memories ', text, re.I)
    if not prefix:
        return None
    parts = text[prefix.end():].split('; ')
    if len(parts) < 2 or len(parts) > MAX_BATCH_ITEMS:
        return None
    parsed = []
    for part in parts:
        match = BATCH_ITEM.fullmatch(part)
        if not match:
            return None
        parsed.append((match['id'], match['new']))
    if len({target for target, _ in parsed}) != len(parsed):
        return None
    return parsed


def batch_request(store, source_turn_id, items, confirmed=False, review_hash=None,
                  request_id=None, principal=None):
    """Preview/commit an exact multi-target manifest bound to one captured turn."""
    token(source_turn_id, 'source_turn_id')
    for name, value in [('review_hash', review_hash), ('request_id', request_id)]:
        if value is not None:
            token(value, name)
    if type(confirmed) is not bool:
        raise ValueError('confirmed must be a boolean')
    if not isinstance(items, list) or not 2 <= len(items) <= MAX_BATCH_ITEMS:
        raise ValueError(f'items must contain 2..{MAX_BATCH_ITEMS} explicit targets')
    normalized = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {
            'target_id', 'replacement', 'replacement_sha256'
        }:
            raise ValueError('each item requires target_id, replacement and replacement_sha256')
        target = item['target_id']
        replacement = item['replacement']
        replacement_hash = item['replacement_sha256']
        token(target, 'target_id')
        if (not isinstance(replacement, str) or not replacement.strip()
                or len(replacement) > 4096 or '\n' in replacement or '\r' in replacement):
            raise ValueError('replacement must be nonempty bounded single-line text')
        expected_hash = hashlib.sha256(replacement.encode('utf-8')).hexdigest()
        if replacement_hash != expected_hash:
            raise ValueError('replacement_sha256 does not match replacement')
        normalized.append({
            'target_id': target,
            'replacement': replacement,
            'replacement_sha256': replacement_hash,
        })
    ids = [item['target_id'] for item in normalized]
    if len(set(ids)) != len(ids):
        raise ValueError('target IDs must be unique within the batch')

    if principal is not None and hasattr(principal, 'role'):
        from palimpsest.domains.storage.security import CredentialRegistry
        CredentialRegistry.require(principal, 'read-write', store.workspace)

    connection = store.transaction() if confirmed else store._connection()
    with connection as db:
        authorize(store, db, source_turn_id, principal)
        source = db.execute(
            '''SELECT s.*,r.actor_json,r.receipt_json FROM source_turns s
               JOIN source_turn_receipts r ON r.source_turn_id=s.id
               WHERE s.id=? AND s.namespace=? AND s.workspace=?''',
            (source_turn_id, store.namespace, store.workspace),
        ).fetchone()
        if source is None or source['redaction'] != 'none':
            raise PermissionError('correction evidence not available')
        receipt = json.loads(source['receipt_json'])
        candidate_id = source['candidate_id']
        if not candidate_id or receipt.get('candidate_id') != candidate_id:
            raise PermissionError('correction evidence not available')
        candidate, _evidence = approval_evidence(store, db, candidate_id, principal)
        if candidate['claim_type'] != 'correction' or candidate['status'] != 'pending':
            raise PermissionError('correction evidence not available')
        require_id(store, db, candidate_id)
        source_actor = json.loads(source['actor_json'])
        parsed = _batch_frame(source['redacted_content'])
        if parsed is None or parsed != [
            (item['target_id'], item['replacement']) for item in normalized
        ]:
            raise ValueError('manifest does not match the exact captured correction batch')
        policy = inspect(store, db, source_actor)
        actor = actor_key(principal)
        rows = []
        conflicted = False
        unavailable = False
        policy_denied = False
        for item in normalized:
            target = item['target_id']
            entry = {
                'target_id': target,
                'replacement_sha256': item['replacement_sha256'],
            }
            try:
                parent = store._get(db, target, owning=True, principal=principal)
            except ValueError:
                entry['status'] = 'unavailable'
                rows.append((entry, None, item))
                conflicted = True
                unavailable = True
                continue
            policy_reason = reason(policy, parent['category'])
            if policy_reason:
                policy_denied = True
            if (parent['status'] != 'active' or parent.get('superseded_by')
                    or str(parent.get('provenance_ref') or '').startswith('knowledge-proposal:')
                    or not support_decision(parent, threshold=store.support_threshold).supported
                    or parent.get('source') == 'canary'
                    or (parent.get('memory_type') == 'preference'
                        and parent.get('preference_state') != 'active')
                    or policy_reason):
                entry['status'] = 'conflict'
                rows.append((entry, parent, item))
                conflicted = True
                continue
            entry.update({
                'status': 'ready',
                'old_content': parent['content'],
                'replacement': item['replacement'],
                'old_content_sha256': hashlib.sha256(parent['content'].encode('utf-8')).hexdigest(),
            })
            rows.append((entry, parent, item))

        payload = {
            'policy_version': VERSION,
            'namespace': store.namespace,
            'workspace': store.workspace,
            'actor': actor,
            'source_turn_id': source_turn_id,
            'consent_version': policy['version'],
            'items': normalized,
            'review_hash': review_hash,
            'confirmed': confirmed,
        }
        idem = store._check_idempotency(db, 'correction_batch', payload, request_id) if confirmed else None
        if isinstance(idem, dict):
            if unavailable or policy_denied:
                raise PermissionError('correction batch not available')
            return idem
        if conflicted:
            result = {
                'status': 'conflict',
                'policy_version': VERSION,
                'source_turn_id': source_turn_id,
                'items': [entry for entry, _parent, _item in rows],
                'message': 'One or more exact targets are unavailable or no longer eligible. No change made.',
            }
            if confirmed:
                if any(entry['status'] == 'unavailable' for entry, _parent, _item in rows):
                    raise PermissionError(result['message'])
                raise IdempotencyConflict(
                    'one or more exact targets changed or became ineligible; preview the batch again'
                )
            return result

        if confirmed and not review_hash:
            raise ValueError('confirmation requires review_hash from an exact batch preview')

        manifest = [
            {
                'target_id': entry['target_id'],
                'old_content_sha256': entry['old_content_sha256'],
                'replacement_sha256': item['replacement_sha256'],
                'parent': parent,
            }
            for entry, parent, item in rows
        ]
        digest = hashlib.sha256(json.dumps(
            {
                'policy_version': VERSION,
                'source_turn_id': source_turn_id,
                'source_actor': source_actor,
                'actor': actor,
                'namespace': store.namespace,
                'workspace': store.workspace,
                'consent_version': policy['version'],
                'manifest': manifest,
            }, sort_keys=True, separators=(',', ':'), ensure_ascii=False
        ).encode('utf-8')).hexdigest()
        if not confirmed:
            return {
                'status': 'review_required',
                'policy_version': VERSION,
                'source_turn_id': source_turn_id,
                'items': [entry for entry, _parent, _item in rows],
                'review_hash': digest,
                'message': 'Review the complete target and replacement hash manifest before confirming once.',
            }
        if not request_id:
            raise ValueError('confirmation requires a unique request_id')
        if review_hash != digest:
            raise IdempotencyConflict('correction batch changed; review the complete manifest again')

        changed = []
        for index, (entry, _parent, item) in enumerate(rows):
            event_request_id = 'correction-batch:' + hashlib.sha256(
                f'{request_id}:{index}'.encode('utf-8')
            ).hexdigest()
            memory = store.correct(
                item['target_id'], item['replacement'],
                'turn:' + source_turn_id, principal=principal,
                event_request_id=event_request_id,
            )
            changed.append({
                'target_id': item['target_id'],
                'old_content_sha256': entry['old_content_sha256'],
                'replacement_sha256': item['replacement_sha256'],
                'memory': memory,
            })
        result = {
            'status': 'corrected',
            'policy_version': VERSION,
            'source_turn_id': source_turn_id,
            'review_hash': digest,
            'items': changed,
        }
        store._save_idempotent_result(db, request_id, 'correction_batch', idem, result)
        store.audit_event(
            request_id, json.dumps(actor), 'correction_batch',
            'correction-batch:' + digest, 'ok',
            details={
                'review_hash': digest,
                'source_turn_id': source_turn_id,
                'items': [
                    {
                        'target_id': item['target_id'],
                        'old_content_sha256': entry['old_content_sha256'],
                        'replacement_sha256': item['replacement_sha256'],
                    }
                    for entry, _parent, item in rows
                ],
            },
        )
        return result
