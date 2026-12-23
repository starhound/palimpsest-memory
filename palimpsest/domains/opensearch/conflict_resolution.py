"""Reviewed two-claim conflict resolution over the native OpenSearch authority.

Recording a decision is not resolution: recall must stop returning the losing
claim while the winner stays available. Both exact current revisions are
written independently with their own conditional update and then re-read; there
is no cross-document transaction and no claim of one. Conflict state is
orthogonal metadata, so a resolution keeps the content revision (and its
`updated_at`) unchanged and never re-enters recall eligibility on its own.

Replaying the same request ID is idempotent: an exact replay returns the stored
receipt, and a partially applied decision is completed rather than duplicated.
A replay that disagrees with the stored decision is refused.
"""
from __future__ import annotations

import hashlib
import json
import re
from uuid import uuid4

from palimpsest.opensearch_authority import _now

POLICY_VERSION = 'authority-conflict-v1'
WINNER = 'resolved_winner'
ALTERNATIVE = 'resolved_alternative'
# SQLite rejects these conflict states at retrieval admission. A missing field
# is an ordinary claim and stays recallable.
BLOCKED = ('unresolved', 'conflict', ALTERNATIVE)
_RESOLVED = (WINNER, ALTERNATIVE)
_MAX_EVENTS = 32


def source_evidence(row):
    """Reviewed evidence token for one claim, from the public read projection."""
    evidence = {key: row.get(key) for key in (
        'source', 'provenance_ref', 'provenance_hash', 'provenance_version',
        'provenance_status', 'stale_status', 'stale_source_hash', 'stale_source_version')}
    evidence['source_ref'] = evidence.get('provenance_ref') or row.get('source')
    evidence['content_hash'] = hashlib.sha256(row['content'].encode()).hexdigest()
    evidence['evidence_hash'] = hashlib.sha256(json.dumps(
        evidence, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return evidence


def _claim(row, ident):
    status = row.get('conflict_status')
    return {'id': ident, 'content': row['content'],
            'conflict_status': status if isinstance(status, str) else None}


class OpenSearchConflictResolution:
    def __init__(self, authority):
        self.authority = authority
        self.namespace, self.workspace = authority.namespace, authority.workspace

    def _scope(self):
        return {'namespace': self.namespace, 'workspace': self.workspace}

    def explain(self, left, right):
        """Compare two exact scoped claims and report any recorded decision."""
        if not isinstance(left, str) or not left.strip() or not isinstance(right, str) or not right.strip():
            raise ValueError('two memory IDs are required')
        if left == right:
            raise ValueError('conflict claims must be distinct')
        a, b = self.authority.inspect(left), self.authority.inspect(right)
        evidence = {left: source_evidence(a), right: source_evidence(b)}
        group, statuses = a.get('conflict_group'), (a.get('conflict_status'), b.get('conflict_status'))
        resolved = (isinstance(group, str) and group and b.get('conflict_group') == group
                    and statuses in ((WINNER, ALTERNATIVE), (ALTERNATIVE, WINNER)))
        aw = set(re.findall(r'\w+', a['content'].lower()))
        bw = set(re.findall(r'\w+', b['content'].lower()))
        same = evidence[left]['source_ref'] == evidence[right]['source_ref']
        return {
            'contract_version': POLICY_VERSION,
            'decision': 'resolved' if resolved else 'abstain',
            'status': 'resolved' if resolved else 'unresolved',
            'left': _claim(a, left), 'right': _claim(b, right),
            'comparison': {'shared_terms': sorted(aw & bw)[:50],
                           'left_only': sorted(aw - bw)[:50], 'right_only': sorted(bw - aw)[:50]},
            'authority_comparison': 'same_source_reference' if same else 'distinct_sources_no_rank_policy',
            'source_evidence': evidence, 'automatic_selection': False,
            'recommended_action': 'use_resolved_winner' if resolved else 'conflict_review',
            **({'conflict_group': group} if resolved else {}),
        }

    def history(self, left, right, limit=50):
        """Read scoped decision events for one claim pair in recorded order."""
        if not isinstance(left, str) or not left.strip() or not isinstance(right, str) or not right.strip():
            raise ValueError('two memory IDs are required')
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError('limit must be between 1 and 500')
        events = []
        for source in (left, right):
            for event in self.authority._read(source)['_source'].get('conflict_events', []):
                if {event.get('left_id'), event.get('right_id')} == {left, right} \
                        and event not in events:
                    events.append(event)
        events.sort(key=lambda event: (event['created_at'], event['event_id']))
        return {'contract_version': POLICY_VERSION, 'scope': self._scope(),
                'events': events[:limit], 'event_count': len(events),
                'truncated': len(events) > limit}

    def _validated(self, left, right, winner, authority, confirmed, reason, citations,
                   source_hashes, request_id):
        for value, name in ((left, 'left'), (right, 'right'), (winner, 'winner'),
                            (authority, 'authority'), (reason, 'reason')):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'{name} must not be blank')
        if confirmed is not True:
            raise ValueError('explicit authority and boolean confirmation are required')
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError('request_id is required for conflict decisions')
        if left == right or winner not in (left, right):
            raise ValueError('winner must be one of two distinct claims')
        if (not isinstance(citations, list) or not citations
                or not all(isinstance(item, str) and item.strip() for item in citations)):
            raise ValueError('citations must be a non-empty list of non-empty strings')
        if (not isinstance(source_hashes, dict) or set(source_hashes) != {left, right}
                or not all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)
                           for value in source_hashes.values())):
            raise ValueError('source_hashes must include reviewed evidence hashes for both claims')

    def _stored(self, events, request_id):
        return next((event for event in events if event.get('request_id') == request_id), None)

    def _event(self, left, right, winner, authority, reason, citations, evidence, actor,
               request_id, group):
        return {'event_id': uuid4().hex, 'conflict_group': group, **self._scope(),
                'left_id': left, 'right_id': right, 'winner_id': winner,
                'authority': authority, 'rationale': reason, 'citations': list(citations),
                'source_snapshot': evidence, 'actor': actor, 'request_id': request_id,
                'policy_version': POLICY_VERSION, 'created_at': _now()}

    def _write_claim(self, ident, status, group, members, event, expected):
        doc = self.authority._read(ident)
        if doc is None:
            raise ValueError('conflict claim is not available')
        row = doc['_source']
        if (doc['_seq_no'], doc['_primary_term']) != expected:
            raise RuntimeError('conflict claim changed during resolution; inspect before retrying')
        events = [item for item in row.get('conflict_events', [])
                  if item.get('event_id') != event['event_id']]
        events = [*events, event][-_MAX_EVENTS:]
        self.authority._write(ident, {**row, 'conflict_status': status, 'conflict_group': group,
                                      'conflict_members': members, 'conflict_events': events}, doc)
        confirmed = self.authority._read(ident)
        if confirmed is None or any(confirmed['_source'].get(key) != value for key, value in
                                    (('conflict_status', status), ('conflict_group', group))):
            raise RuntimeError('conflict resolution readback mismatch; inspect before retrying')

    def resolve(self, left, right, winner, authority, confirmed, reason, citations,
                source_hashes, request_id, *, actor):
        """Record one reviewed decision, then require it to be visible on readback."""
        self._validated(left, right, winner, authority, confirmed, reason, citations,
                        source_hashes, request_id)
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError('an authenticated conflict reviewer is required')
        claims = {}
        for ident in (left, right):
            doc = self.authority._read(ident)
            if doc is None or not self.authority._current(doc, ident) \
                    or not self.authority._not_expired(doc['_source']):
                raise ValueError('conflict claim is not eligible; use its explicit lifecycle repair path')
            if doc['_source'].get('source') == 'canary':
                raise ValueError('conflict claim is not eligible; use its explicit lifecycle repair path')
            claims[ident] = doc
        evidence = {ident: source_evidence(self.authority.inspect(ident)) for ident in (left, right)}
        for ident, expected in source_hashes.items():
            if evidence[ident]['evidence_hash'] != expected:
                raise ValueError('source evidence changed; refresh conflict review')
        members = [left, right]
        replay = {ident: self._stored(doc['_source'].get('conflict_events', []), request_id)
                  for ident, doc in claims.items()}
        stored = replay[left] or replay[right]
        if stored is not None:
            if (stored['winner_id'] != winner or stored['authority'] != authority
                    or stored['rationale'] != reason or stored['citations'] != list(citations)
                    or stored['source_snapshot'] != evidence):
                raise ValueError('conflict resolution replay conflict')
            # An exact replay returns the original receipt and completes a
            # decision that only reached one claim.
            for ident, doc in claims.items():
                status = WINNER if ident == winner else ALTERNATIVE
                if (replay[ident] is None or doc['_source'].get('conflict_status') != status
                        or doc['_source'].get('conflict_group') != stored['conflict_group']):
                    self._write_claim(ident, status, stored['conflict_group'], members, stored,
                                      (doc['_seq_no'], doc['_primary_term']))
            return {'status': 'resolved', 'winner': winner, 'alternatives': members,
                    'authority': stored['authority'], 'reason': stored['rationale'],
                    'citations': stored['citations'], 'conflict_group': stored['conflict_group'],
                    'event_id': stored['event_id'], 'automatic_selection': False,
                    'replayed': True}
        groups = {doc['_source'].get('conflict_group') for doc in claims.values()}
        if None not in groups and len(groups) > 1:
            raise ValueError('review the complete conflict group before resolving')
        for doc in claims.values():
            recorded = doc['_source'].get('conflict_members')
            if recorded is not None and sorted(recorded) != sorted(members):
                raise ValueError('review the complete conflict group before resolving')
        group = uuid4().hex
        event = self._event(left, right, winner, authority, reason, citations, evidence,
                            actor, request_id, group)
        written = []
        for ident in (left, right):
            doc = claims[ident]
            try:
                self._write_claim(ident, WINNER if ident == winner else ALTERNATIVE, group,
                                  members, event, (doc['_seq_no'], doc['_primary_term']))
            except Exception:
                if written:
                    raise RuntimeError('conflict resolution partially applied; inspect before retrying') from None
                raise
            written.append(ident)
        return {'status': 'resolved', 'winner': winner, 'alternatives': members,
                'authority': authority, 'reason': reason, 'citations': list(citations),
                'conflict_group': group, 'event_id': event['event_id'],
                'automatic_selection': False, 'replayed': False}
