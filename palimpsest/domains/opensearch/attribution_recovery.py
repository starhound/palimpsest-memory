"""Explicit migration of verified attribution receipts to a restored authority.

Attribution receipt IDs, storage keys and seals bind the authority cluster and
index UUIDs that issued them. A restored receipt index therefore stays a
source-authority archive: ordinary startup must keep refusing it, and no
metadata-only pin repair is allowed.

This module implements the explicit alternative. An operator supplies an exact
inventory of owned receipt handles. Each source receipt is read and verified
through the throwaway ``for_recovery`` view (source pins plus the original
operator key), then written as a fresh target-bound copy into a separately
initialized live receipt index. The source index is never modified. Feedback
keeps its original keyed note commitment, which stays bound to the source
feedback handle because the note itself is never stored.

Public receipt handles are preserved so an owner can keep using the handles it
already has. The query is not stored, so a later identical retrieval derives a
new target-bound handle; migrated handles are not a deduplication guarantee.

Call ``plan`` first: it is read-only and refuses unverifiable inventory,
ambiguous ownership, source seal failures, conflicting target rows and identity
drift. ``apply`` re-verifies the same evidence before writing anything and is
idempotent for an exact replay. This is a local operator procedure, not a
serving endpoint and not a cross-index transaction.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re

from palimpsest.opensearch_attribution import (
    POLICY_VERSION,
    OpenSearchRetrievalAttribution,
    _EVENT_FIELDS,
    _FEEDBACK_FIELDS,
    _POINT_EVENT_FIELDS,
    _ReceiptNotFound,
    _is_receipt_id,
    _scalar_text,
)
from palimpsest.opensearch_authority import _string

CONTRACT_VERSION = 'opensearch-attribution-recovery-migration-v1'
MAX_ITEMS = 1000
_EVENT_INVENTORY = frozenset({'id', 'agent', 'deployment'})
_FEEDBACK_INVENTORY = frozenset({'id', 'attribution_id', 'agent', 'deployment'})
_HEX = frozenset('0123456789abcdef')
_OPAQUE = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')


class AttributionMigrationRefused(ValueError):
    """The source or target cannot be migrated without guessing or rebinding."""


class AttributionMigrationIncomplete(RuntimeError):
    """Some target writes were confirmed; retry the same plan to continue."""

    def __init__(self, report):
        self.report = report
        super().__init__('attribution migration incomplete; retry the same verified plan')


def _pin(value):
    if (type(value) is not tuple or len(value) != 2
            or any(not isinstance(item, str) or _OPAQUE.fullmatch(item) is None
                   or item == '_na_' for item in value)):
        raise AttributionMigrationRefused('declared target receipt pin is invalid')
    return value


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode('utf-8')).hexdigest()


def _owner_binding(key, namespace, workspace, kind, agent, deployment):
    return hmac.new(key, _canonical([CONTRACT_VERSION, 'owner', namespace, workspace,
                                     kind, agent, deployment]).encode('ascii'),
                    hashlib.sha256).hexdigest()


def _text(value, field, limit=128):
    try:
        return _scalar_text(_string(value, field, limit), field)
    except ValueError:
        raise AttributionMigrationRefused(f'invalid inventory {field}') from None


def _inventory(value):
    if not isinstance(value, dict) or set(value) != {'events', 'feedback'}:
        raise AttributionMigrationRefused('inventory must contain exactly events and feedback')
    events, feedback = value['events'], value['feedback']
    if not isinstance(events, list) or not isinstance(feedback, list):
        raise AttributionMigrationRefused('inventory events and feedback must be lists')
    if not 1 <= len(events) + len(feedback) <= MAX_ITEMS:
        raise AttributionMigrationRefused('inventory is empty or exceeds its bound')
    prepared_events, prepared_feedback = [], []
    seen_events, seen_feedback = set(), set()
    for item in events:
        if not isinstance(item, dict) or set(item) != _EVENT_INVENTORY:
            raise AttributionMigrationRefused('invalid inventory event fields')
        ident = item['id']
        if not _is_receipt_id(ident):
            raise AttributionMigrationRefused('invalid inventory receipt id')
        if ident in seen_events:
            raise AttributionMigrationRefused('duplicate inventory event')
        seen_events.add(ident)
        prepared_events.append({'id': ident, 'agent': _text(item['agent'], 'agent'),
                                'deployment': _text(item['deployment'], 'deployment')})
    for item in feedback:
        if not isinstance(item, dict) or set(item) != _FEEDBACK_INVENTORY:
            raise AttributionMigrationRefused('invalid inventory feedback fields')
        ident, parent = item['id'], item['attribution_id']
        if not _is_receipt_id(ident) or not _is_receipt_id(parent):
            raise AttributionMigrationRefused('invalid inventory feedback receipt id')
        if ident in seen_feedback:
            raise AttributionMigrationRefused('duplicate inventory feedback')
        seen_feedback.add(ident)
        prepared_feedback.append({'id': ident, 'attribution_id': parent,
                                  'agent': _text(item['agent'], 'agent'),
                                  'deployment': _text(item['deployment'], 'deployment')})
    prepared_events.sort(key=lambda row: (row['id'], row['agent'], row['deployment']))
    prepared_feedback.sort(key=lambda row: (row['id'], row['attribution_id'],
                                            row['agent'], row['deployment']))
    return prepared_events, prepared_feedback


def _views(recovery, live, target_receipts):
    """Require one source-bound archive view and one declared target-bound live view."""
    target_receipts = _pin(target_receipts)
    if (not isinstance(recovery, OpenSearchRetrievalAttribution)
            or getattr(recovery, '_recovery', None) is None):
        raise AttributionMigrationRefused('source recovery view is required')
    if (not isinstance(live, OpenSearchRetrievalAttribution)
            or getattr(live, '_recovery', None) is not None):
        raise AttributionMigrationRefused('live target view is required')
    if (recovery.namespace, recovery.workspace) != (live.namespace, live.workspace):
        raise AttributionMigrationRefused('source and target scope differ')
    if type(recovery._key) is not bytes or type(live._key) is not bytes:
        raise AttributionMigrationRefused('attribution operator key is required')
    if not hmac.compare_digest(recovery._key, live._key):
        raise AttributionMigrationRefused('source and target operator keys differ')
    try:
        recovery.verify()
    except Exception:
        raise AttributionMigrationRefused('source recovery verification failed') from None
    try:
        live.verify()
    except Exception:
        raise AttributionMigrationRefused('live target authority or receipt index verification failed') from None
    binding = recovery._recovery
    if recovery.authority._pin != binding.target_authority or recovery._index._pin != binding.target_receipts:
        raise AttributionMigrationRefused('recovery view does not match the explicit binding')
    if live.authority._pin != binding.target_authority:
        raise AttributionMigrationRefused('live target authority pin does not match the recovery binding')
    if live._index._pin != target_receipts:
        raise AttributionMigrationRefused('live target receipt index does not match the declared pin')
    # Never migrate a source archive into itself: a fresh target index is required.
    if live._index._pin == binding.target_receipts or live._index._pin[0] != binding.target_authority[0]:
        raise AttributionMigrationRefused('live target receipt index must be a distinct target-bound index')
    if binding.source_authority == binding.target_authority:
        raise AttributionMigrationRefused('source and target authority are the same')
    return binding


def _event_fields(recovery, storage_key, event_id):
    try:
        public = recovery._read_event(storage_key, event_id)
    except Exception:
        raise AttributionMigrationRefused('source attribution receipt not found or unverifiable') from None
    fields = {'policy_version': POLICY_VERSION, 'memory_id': public['memory_id'],
              'memory_revision': public['revision'], 'event': public['event']}
    if 'as_of' in public:
        fields['as_of'] = public['as_of']
    return fields


def _feedback_fields(recovery, storage_key, feedback_id, parent_storage_key):
    try:
        fields = recovery._read_receipt(storage_key, _FEEDBACK_FIELDS)
    except Exception:
        raise AttributionMigrationRefused('source attribution feedback not found or unverifiable') from None
    if fields.get('attribution_key') != parent_storage_key:
        raise AttributionMigrationRefused('source attribution feedback parent mismatch')
    signal = fields.get('usefulness'), fields.get('factuality')
    commitment = fields.get('note_commitment')
    if (any(value is not None and (type(value) not in (int, float) or not 0 <= value <= 1)
            for value in signal)
            or not isinstance(commitment, str) or len(commitment) != 64
            or any(char not in _HEX for char in commitment)):
        raise AttributionMigrationRefused('source attribution feedback is malformed')
    return fields


def _target_state(live, storage_key, fields, allowed):
    try:
        current = live._read_receipt(storage_key, *allowed)
    except _ReceiptNotFound:
        return 'create', None
    except Exception:
        raise AttributionMigrationRefused('target attribution receipt is unverifiable') from None
    if current != fields:
        raise AttributionMigrationRefused('target attribution receipt conflicts with the source')
    return 'unchanged', _digest(current)


def plan(recovery, live, *, inventory, target_receipts):
    """Read-only migration plan; refusals happen before any target write."""
    prepared_events, prepared_feedback = _inventory(inventory)
    binding = _views(recovery, live, target_receipts)
    namespace, workspace = live.namespace, live.workspace
    events, event_by_key = [], {}
    for item in prepared_events:
        actor = [item['agent'], item['deployment']]
        source_key = recovery._storage_key('event', actor, item['id'])
        fields = _event_fields(recovery, source_key, item['id'])
        target_key = live._storage_key('event', actor, item['id'])
        action, current_digest = _target_state(
            live, target_key, fields, (_EVENT_FIELDS, _POINT_EVENT_FIELDS))
        entry = {'id': item['id'], 'kind': 'event', 'action': action,
                 'source_key': source_key, 'target_key': target_key,
                 'fields': fields,
                 'source_digest': _digest([CONTRACT_VERSION, 'event', source_key, fields]),
                 'target_digest': _digest([CONTRACT_VERSION, 'event', target_key, fields]),
                 'current_digest': current_digest,
                 'owner_binding': _owner_binding(recovery._key, namespace, workspace,
                                                 'event', *actor)}
        events.append(entry)
        event_by_key[(item['id'], item['agent'], item['deployment'])] = entry
    feedback = []
    for item in prepared_feedback:
        actor = [item['agent'], item['deployment']]
        parent = event_by_key.get((item['attribution_id'], item['agent'], item['deployment']))
        if parent is None:
            raise AttributionMigrationRefused('inventory feedback parent event is missing')
        source_key = recovery._storage_key('feedback', actor, item['id'])
        fields = dict(_feedback_fields(recovery, source_key, item['id'], parent['source_key']))
        target_fields = {**fields, 'attribution_key': parent['target_key']}
        target_key = live._storage_key('feedback', actor, item['id'])
        action, current_digest = _target_state(live, target_key, target_fields, (_FEEDBACK_FIELDS,))
        feedback.append({'id': item['id'], 'attribution_id': item['attribution_id'],
                         'kind': 'feedback', 'action': action,
                         'source_key': source_key, 'target_key': target_key,
                         'parent_source_key': parent['source_key'],
                         'parent_target_key': parent['target_key'],
                         'fields': target_fields,
                         'source_digest': _digest([CONTRACT_VERSION, 'feedback', source_key, fields]),
                         'target_digest': _digest([CONTRACT_VERSION, 'feedback', target_key, target_fields]),
                         'current_digest': current_digest,
                         'owner_binding': _owner_binding(recovery._key, namespace, workspace,
                                                         'feedback', *actor)})
    counts = {'events': len(events), 'feedback': len(feedback),
              'create': sum(row['action'] == 'create' for row in [*events, *feedback]),
              'unchanged': sum(row['action'] == 'unchanged' for row in [*events, *feedback])}
    result = {
        'contract_version': CONTRACT_VERSION,
        'status': 'ready' if counts['create'] else 'noop',
        'scope': {'namespace': namespace, 'workspace': workspace},
        'source_identity': list(binding.source_authority),
        'source_receipts': binding.source_receipts_name,
        'target_identity': list(binding.target_authority),
        'recovered_receipts': list(binding.target_receipts),
        'target_receipts': list(live._index._pin),
        'counts': counts,
        'events': events,
        'feedback': feedback,
        'automatic_retry': False,
        'cross_index_atomicity': False,
        'source_unchanged': True,
    }
    result['plan_digest'] = _digest({key: value for key, value in result.items() if key != 'plan_digest'})
    result['plan_authenticator'] = hmac.new(
        recovery._key, _canonical([CONTRACT_VERSION, 'plan-authenticator', result]).encode('ascii'),
        hashlib.sha256).hexdigest()
    return result


_PLAN_KEYS = frozenset({
    'contract_version', 'status', 'scope', 'source_identity', 'source_receipts',
    'target_identity', 'recovered_receipts', 'target_receipts', 'counts', 'events',
    'feedback', 'automatic_retry', 'cross_index_atomicity', 'source_unchanged',
    'plan_digest', 'plan_authenticator',
})
_ITEM_KEYS = {'id': str, 'kind': str, 'action': str, 'source_key': str, 'target_key': str,
              'fields': dict, 'source_digest': str, 'target_digest': str,
              'current_digest': (str, type(None)), 'owner_binding': str}
_FEEDBACK_ITEM_KEYS = {**_ITEM_KEYS, 'attribution_id': str,
                       'parent_source_key': str, 'parent_target_key': str}


def _allowed(entry):
    return (_EVENT_FIELDS, _POINT_EVENT_FIELDS) if entry['kind'] == 'event' else (_FEEDBACK_FIELDS,)


def _source_fields(recovery, entry):
    """Re-read one verified source row and return its fields plus plan digest."""
    if entry['kind'] == 'event':
        fields = _event_fields(recovery, entry['source_key'], entry['id'])
    else:
        fields = recovery._read_receipt(entry['source_key'], _FEEDBACK_FIELDS)
        if fields.get('attribution_key') != entry['parent_source_key']:
            raise AttributionMigrationRefused('source attribution feedback parent changed')
    return fields, _digest([CONTRACT_VERSION, entry['kind'], entry['source_key'], fields])


def _target_fields(entry, source_fields):
    """Derive target fields from the re-read source, never from plan text alone."""
    if entry['kind'] == 'event':
        return source_fields
    return {**source_fields, 'attribution_key': entry['parent_target_key']}


def _target_digest(entry, target_fields):
    return _digest([CONTRACT_VERSION, entry['kind'], entry['target_key'], target_fields])


_EVENT_INVENTORY_BASE = set(_ITEM_KEYS)


def _verify_plan(planned, binding, target_pin, namespace, workspace, key):
    if not isinstance(planned, dict) or set(planned) != _PLAN_KEYS:
        raise AttributionMigrationRefused('attribution migration plan is not a supported contract')
    if planned.get('contract_version') != CONTRACT_VERSION:
        raise AttributionMigrationRefused('attribution migration plan contract version mismatch')
    payload = {key: value for key, value in planned.items()
               if key not in ('plan_digest', 'plan_authenticator')}
    if planned.get('plan_digest') != _digest(payload):
        raise AttributionMigrationRefused('attribution migration plan digest mismatch')
    auth_payload = {key: value for key, value in planned.items() if key != 'plan_authenticator'}
    expected_auth = hmac.new(
        # Operator key is supplied by the verified recovery view at apply time.
        # `binding` intentionally contains no secret; caller passes it below.
        key, _canonical([CONTRACT_VERSION, 'plan-authenticator', auth_payload]).encode('ascii'),
        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(planned.get('plan_authenticator', ''), expected_auth):
        raise AttributionMigrationRefused('attribution migration plan authentication failed')
    if (planned.get('source_identity') != list(binding.source_authority)
            or planned.get('source_receipts') != binding.source_receipts_name
            or planned.get('target_identity') != list(binding.target_authority)
            or planned.get('recovered_receipts') != list(binding.target_receipts)
            or planned.get('target_receipts') != list(target_pin)
            or planned.get('scope') != {'namespace': namespace, 'workspace': workspace}):
        raise AttributionMigrationRefused('attribution migration plan identity or scope changed')
    if planned.get('status') not in ('ready', 'noop') or planned.get('automatic_retry') is not False:
        raise AttributionMigrationRefused('attribution migration plan policy fields are invalid')
    events, feedback = planned.get('events'), planned.get('feedback')
    if not isinstance(events, list) or not isinstance(feedback, list):
        raise AttributionMigrationRefused('attribution migration plan items are invalid')
    if not 1 <= len(events) + len(feedback) <= MAX_ITEMS:
        raise AttributionMigrationRefused('attribution migration plan item count is invalid')
    expected = {'events': len(events), 'feedback': len(feedback),
                'create': sum(item.get('action') == 'create' for item in [*events, *feedback]),
                'unchanged': sum(item.get('action') == 'unchanged' for item in [*events, *feedback])}
    if planned.get('counts') != expected:
        raise AttributionMigrationRefused('attribution migration plan counts are inconsistent')
    if (planned.get('status') == 'ready') != bool(expected['create']):
        raise AttributionMigrationRefused('attribution migration plan status is inconsistent')
    seen_events, seen_feedback = set(), set()
    for item in [*events, *feedback]:
        keys = _EVENT_INVENTORY_BASE if item.get('kind') == 'event' else _FEEDBACK_ITEM_KEYS
        if not isinstance(item, dict) or set(item) != set(keys):
            raise AttributionMigrationRefused('attribution migration plan item fields are invalid')
        if (not _is_receipt_id(item.get('id')) or item.get('action') not in ('create', 'unchanged')
                or item.get('kind') not in ('event', 'feedback')
                or any(not isinstance(item.get(key), str) or len(item[key]) != 64
                       or any(char not in _HEX for char in item[key])
                       for key in ('source_key', 'target_key', 'source_digest',
                                   'target_digest', 'owner_binding'))
                or not isinstance(item.get('fields'), dict)
                or _target_digest(item, item['fields']) != item['target_digest']):
            raise AttributionMigrationRefused('attribution migration plan item binding is invalid')
        if item['kind'] == 'event':
            if item['id'] in seen_events:
                raise AttributionMigrationRefused('attribution migration plan repeats an event')
            seen_events.add(item['id'])
        else:
            if (item['id'] in seen_feedback or not _is_receipt_id(item.get('attribution_id'))
                    or any(not isinstance(item.get(key), str) or len(item[key]) != 64
                           or any(char not in _HEX for char in item[key])
                           for key in ('parent_source_key', 'parent_target_key'))
                    or item['fields'].get('attribution_key') != item['parent_target_key']):
                raise AttributionMigrationRefused('attribution migration plan feedback binding is invalid')
            seen_feedback.add(item['id'])
    return planned


def _report(planned, results, status, counts, source_unchanged):
    return {
        'contract_version': CONTRACT_VERSION,
        'status': status,
        'scope': planned['scope'],
        'source_identity': planned['source_identity'],
        'source_receipts': planned['source_receipts'],
        'target_identity': planned['target_identity'],
        'recovered_receipts': planned['recovered_receipts'],
        'target_receipts': planned['target_receipts'],
        'plan_digest': planned['plan_digest'],
        'counts': counts,
        'items': results,
        'source_unchanged': source_unchanged,
        'automatic_retry': False,
        'cross_index_atomicity': False,
        'seal_binding': 'target-authority-and-receipt-index',
    }


def _result(entry, action):
    result = {'kind': entry['kind'], 'id': entry['id'], 'action': action,
              'target_digest': entry['target_digest']}
    if entry['kind'] == 'feedback':
        result['attribution_id'] = entry['attribution_id']
    return result


def apply(planned, recovery, live, *, target_receipts):
    """Write verified target-bound copies; an exact replay is a no-op."""
    binding = _views(recovery, live, target_receipts)
    _verify_plan(planned, binding, target_receipts, live.namespace, live.workspace, recovery._key)
    entries = [*planned['events'], *planned['feedback']]
    states, fields_by_id = {}, {}
    try:
        for entry in entries:
            source_fields, digest = _source_fields(recovery, entry)
            if digest != entry['source_digest']:
                raise AttributionMigrationRefused('source attribution receipt changed after planning')
            target_fields = _target_fields(entry, source_fields)
            if _target_digest(entry, target_fields) != entry['target_digest']:
                raise AttributionMigrationRefused('target attribution receipt binding changed after planning')
            fields_by_id[id(entry)] = target_fields
            states[id(entry)] = _target_state(live, entry['target_key'], target_fields,
                                              _allowed(entry))
    except AttributionMigrationRefused:
        raise
    except Exception:
        raise AttributionMigrationRefused('attribution migration preflight failed') from None

    results, created, unchanged = [], 0, 0
    try:
        for entry in entries:
            action, _ = states[id(entry)]
            target_fields = fields_by_id[id(entry)]
            if action == 'create':
                live._create_receipt(entry['target_key'], target_fields)
                current = live._read_receipt(entry['target_key'], *_allowed(entry))
                if (current != target_fields
                        or _target_digest(entry, current) != entry['target_digest']):
                    raise RuntimeError('target attribution receipt readback mismatch')
                created += 1
                results.append(_result(entry, 'created'))
            else:
                unchanged += 1
                results.append(_result(entry, 'unchanged'))
    except Exception:
        counts = {'events': len(planned['events']), 'feedback': len(planned['feedback']),
                  'created': created, 'unchanged': unchanged,
                  'pending': len(entries) - len(results)}
        source_unchanged = _source_unchanged(recovery, entries)
        raise AttributionMigrationIncomplete(
            _report(planned, results, 'partial', counts, source_unchanged)) from None

    if not _source_unchanged(recovery, entries):
        counts = {'events': len(planned['events']), 'feedback': len(planned['feedback']),
                  'created': created, 'unchanged': unchanged, 'pending': 0}
        raise AttributionMigrationIncomplete(
            _report(planned, results, 'partial', counts, False)) from None
    counts = {'events': len(planned['events']), 'feedback': len(planned['feedback']),
              'created': created, 'unchanged': unchanged, 'pending': 0}
    return _report(planned, results, 'applied' if created else 'noop', counts, True)


def _source_unchanged(recovery, entries):
    try:
        return all(_source_fields(recovery, entry)[1] == entry['source_digest'] for entry in entries)
    except Exception:
        return False
