"""Read correction events committed atomically with retained revisions."""
from __future__ import annotations

import hashlib
from itertools import pairwise

from .correction_diff import field_diff
from .opensearch_authority import _ID
from .temporal import instant_value

_POLICY = 'opensearch-correction-event-v1'


def _read_retained(authority, ident):
    # _read checks concrete index, ID, scope, CAS token and document shape.
    try:
        doc = authority._read(ident)
    except TypeError:
        raise RuntimeError('invalid OpenSearch revision readback') from None
    if doc is None or doc['_source']['state'] != 'active':
        raise ValueError('memory not available')
    if '_shards' in doc:
        shards = doc['_shards']
        if not isinstance(shards, dict) or type(shards.get('failed')) is not int or shards['failed'] != 0:
            raise RuntimeError('incomplete OpenSearch revision readback')
    if not authority._not_expired(doc['_source']):
        raise ValueError('memory not available')
    return doc


def _confirm_retained(authority, ident, original):
    # Check again before releasing a prepared payload. This is a per-document
    # readback guard, not a lock against writes after that readback.
    current = _read_retained(authority, ident)
    authority.verify()
    if current != original:
        raise RuntimeError('OpenSearch revision changed during readback')
    if not authority._not_expired(current['_source']):
        raise ValueError('memory not available')


def inspect_retained(authority, ident):
    """Expiry-aware replacement for the authority app's history-bearing inspect."""
    authority.verify()
    doc = _read_retained(authority, ident)
    row = doc['_source']
    result = {**authority._public(ident, row), 'history': list(row.get('history', []))}
    # Keep this view identical to the authority app's inspect, including the
    # reviewed conflict state that recall withholds.
    result['conflict_status'] = row.get('conflict_status')
    result['conflict_group'] = row.get('conflict_group')
    _confirm_retained(authority, ident, doc)
    return result


def _revisions(row):
    history = row.get('history', [])
    temporal = {item['revision']: item for item in row.get('temporal_history', [])}
    revisions = []
    previous = 0
    for snapshot in [*history, row]:
        revision = snapshot['revision']
        if revision <= previous or snapshot['category'] != row['category']:
            raise RuntimeError('invalid OpenSearch revision order or category')
        previous = revision
        tip = snapshot is row
        times = row if tip else temporal.get(revision, {})
        start, end = times.get('valid_from'), times.get('valid_to')
        start_value, end_value = instant_value(start), instant_value(end)
        if ((start is not None and start_value is None) or (end is not None and end_value is None)
                or (not tip and times and end is None)
                or (start_value is not None and end_value is not None and end_value < start_value)):
            raise RuntimeError('invalid OpenSearch revision interval')
        redacted = snapshot.get('redacted') is True
        content_sha256 = snapshot.get('content_sha256') if redacted else None
        if redacted and (not isinstance(content_sha256, str) or len(content_sha256) != 64):
            raise RuntimeError('invalid OpenSearch redacted revision')
        revisions.append({'revision': revision, 'updated_at': snapshot['updated_at'],
                          'content': None if redacted else snapshot['content'],
                          'content_sha256': content_sha256,
                          'source': snapshot['source'],
                          'category': snapshot['category'],
                          'status': 'redacted' if redacted else ('active' if tip else 'superseded'),
                          't_valid': start, 't_invalid': end})
    return revisions


def select_retained_revision(authority, ident, revision):
    """Select one audit snapshot by exact revision, without temporal eligibility or bodies."""
    if type(revision) is not int or revision < 1:
        raise ValueError('revision must be a positive integer')
    authority.verify()
    doc = _read_retained(authority, ident)
    selected = next((item for item in _revisions(doc['_source']) if item['revision'] == revision), None)
    if selected is None:
        raise ValueError('memory not available')
    if selected['content'] is None:
        selected.pop('content')
        digest = selected.pop('content_sha256')
    else:
        digest = hashlib.sha256(selected.pop('content').encode('utf-8')).hexdigest()
    _confirm_retained(authority, ident, doc)
    return {'id': ident, **selected, 'content_sha256': digest}


def _validate_correction_event(event, before, after):
    closed, opened = before['t_invalid'], after['t_valid']
    if closed is not None and opened is not None and instant_value(closed) != instant_value(opened):
        raise RuntimeError('inconsistent OpenSearch correction boundary')
    if opened is not None and instant_value(opened) != instant_value(event['effective_at']):
        raise RuntimeError('inconsistent OpenSearch correction event')

    def content_sha(row):
        return row.get('content_sha256') if row.get('content') is None else hashlib.sha256(row['content'].encode('utf-8')).hexdigest()

    if (event['old_source'] != before['source'] or event['source_ref'] != after['source']
            or event['old_content_sha256'] != content_sha(before)
            or event['new_content_sha256'] != content_sha(after)):
        raise RuntimeError('OpenSearch correction event does not match revisions')
    return closed is not None and opened is not None


def select_correction_edge(authority, ident, event_id):
    """Resolve one committed correction to its exact retained revision selectors."""
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise ValueError('invalid memory id')
    if not isinstance(event_id, str) or not _ID.fullmatch(event_id):
        raise ValueError('invalid event id')
    authority.verify()
    doc = _read_retained(authority, ident)
    row = doc['_source']
    matches = [event for event in row.get('correction_events', []) if event['event_id'] == event_id]
    if not matches:
        raise ValueError('memory not available')
    if len(matches) != 1:
        raise RuntimeError('ambiguous OpenSearch correction event')
    event = matches[0]
    revisions = {item['revision']: item for item in _revisions(row)}
    # A retention write can advance the tip without retaining the event's endpoint.
    before, after = revisions.get(event['old_revision']), revisions.get(event['new_revision'])
    if before is None or after is None:
        raise ValueError('memory not available')
    if not _validate_correction_event(event, before, after):
        raise RuntimeError('incomplete OpenSearch correction boundary')
    _confirm_retained(authority, ident, doc)
    return {'contract_version': 'correction-edge-v1', 'event_id': event_id,
            'before': {'id': ident, 'revision': before['revision']},
            'after': {'id': ident, 'revision': after['revision']}}


def correction_history(authority, ident, limit=50):
    """Return committed events only; legacy snapshots do not invent events."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('limit must be between 1 and 500')
    authority.verify()
    doc = _read_retained(authority, ident)
    scope = dict(authority.scope)
    revisions = _revisions(doc['_source'])
    if len(doc['_source'].get('correction_events', [])) != len(revisions) - 1:
        raise RuntimeError('legacy correction history has no durable event evidence')
    events = []
    stored = {event['old_revision']: event for event in doc['_source'].get('correction_events', [])}
    for before, after in pairwise(revisions):
        event = stored.pop(before['revision'], None)
        if event is None:
            continue
        retained = _validate_correction_event(event, before, after)
        if len(events) >= limit:
            continue
        events.append({
            'event_id': event['event_id'],
            **scope, 'old_fact_id': ident, 'new_fact_id': ident,
            'old_source': event['old_source'], 'source_ref': event['source_ref'],
            'old_content_sha256': event['old_content_sha256'], 'new_content_sha256': event['new_content_sha256'],
            'actor': event['actor'], 'request_id': event['request_id'], 'policy_version': _POLICY,
            'effective_at': event['effective_at'], 'created_at': event['created_at'],
            'field_diff': field_diff(before, after, retained=retained),
        })
    if stored:
        raise RuntimeError('orphan OpenSearch correction event')
    event_count = len(doc['_source'].get('correction_events', []))
    _confirm_retained(authority, ident, doc)
    return {'contract_version': 'correction-lineage-v1', 'fact_id': ident, 'chain_root': ident,
            'scope': scope, 'events': events, 'event_count': event_count, 'truncated': event_count > limit}
