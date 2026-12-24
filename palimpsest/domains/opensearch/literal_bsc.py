"""Explicit literal BSC projections stored as scoped OpenSearch aggregates.

Linked writes require a currently eligible source, unlike SQLite's permissive
unbound write. They bind its revision as well as content: any source revision
change retires the projection, even if the content is unchanged. Linked reads
exclude canaries and require a current validity window. By default only native
scope and active-source checks apply. Strict mode additionally requires an
admin-attested, revision-bound source policy in the dedicated BSC index. This
is admission for linked BSC projections, not an ACL on authority memories or
standalone literals. Enumeration uses search_after, not a snapshot: concurrent
insertions before the cursor may be missed, never silently truncated.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone

from palimpsest import holographic
from palimpsest.opensearch_aggregate import AggregateConflict, _digest
from palimpsest.opensearch_search_envelope import complete_search_execution
from palimpsest.retrieval import support_decision
from palimpsest.security import CredentialRegistry, Principal
from palimpsest.temporal import instant_value

_POLICY_FIELDS = frozenset({'visibility', 'owner_agent', 'owner_deployment', 'support_score',
                            'provenance_complete', 'provenance_status', 'stale_status', 'conflict_status'})


def _fraction(value):
    return type(value) in (int, float) and 0 <= value <= 1


def _valid_policy(policy):
    if not isinstance(policy, dict) or policy.keys() != _POLICY_FIELDS:
        return False
    visibility = policy['visibility']
    owners = policy['owner_agent'], policy['owner_deployment']
    if visibility in ('global', 'workspace'):
        if owners != (None, None):
            return False
    elif visibility in ('private', 'agent'):
        if not all(isinstance(owner, str) and owner.strip() and len(owner) <= 256 and '\x00' not in owner
                   for owner in owners):
            return False
    else:
        return False
    return (_fraction(policy['support_score'])
            and type(policy['provenance_complete']) is bool
            and policy['provenance_status'] in ('verified', 'imported', 'legacy', 'superseded', 'unverifiable')
            and policy['stale_status'] in ('current', 'revalidated', 'superseded', 'unverifiable')
            and policy['conflict_status'] in (None, 'unresolved', 'conflict', 'resolved_alternative', 'resolved_winner'))


def _text(value, name, maximum):
    if not isinstance(value, str) or not value or len(value) > maximum or '\x00' in value:
        raise ValueError('invalid ' + name)
    return value


def _dimensions(value):
    if type(value) is not int or not 256 <= value <= 65536:
        raise ValueError('invalid dimensions')
    return value


class OpenSearchLiteralBSC:
    def __init__(self, aggregates, authority, *, strict_sources: bool = False, support_threshold: float = 0.5):
        self.repo = aggregates
        self.authority = authority
        if type(strict_sources) is not bool or (strict_sources and authority is None):
            raise ValueError('strict BSC sources require an OpenSearch authority')
        if not _fraction(support_threshold):
            raise ValueError('invalid support threshold')
        self.strict_sources = strict_sources
        self._support_threshold = support_threshold
        if authority is not None and authority.scope != aggregates.scope:
            raise ValueError('authority scope mismatch')

    @staticmethod
    def _policy_id(memory_id):
        # Outside the projection prefix and unreachable through literal put tools.
        return 'literal-source-policy-' + _digest(memory_id)

    def set_source_policy(self, memory_id, policy, *, expected_source_revision, expected_revision, request_id, principal):
        """Attest one source revision as admin; null policy revokes admission."""
        CredentialRegistry.require(principal, 'admin', self.repo.workspace)
        if not self.strict_sources:
            raise ValueError('strict BSC sources not enabled')
        if policy is not None and not _valid_policy(policy):
            raise ValueError('invalid source policy')
        if (type(expected_source_revision) is not int or expected_source_revision < 1
                or type(expected_revision) is not int or expected_revision < 0):
            raise ValueError('invalid revision')
        binding, _ = self._linked_source(memory_id)
        if binding['revision'] != expected_source_revision:
            raise AggregateConflict('source revision changed; inspect before retrying')
        ident = self._policy_id(memory_id)
        payload = {'binding': binding, 'policy': policy}
        if expected_revision == 0:
            row = self.repo.create(ident, payload, request_id=request_id)
        else:
            row = self.repo.update(ident, expected_revision=expected_revision, changes=payload, request_id=request_id)
        return {'id': memory_id, 'revision': row['revision']}

    def _source_admitted(self, memory_id, binding, category, principal):
        if not isinstance(principal, Principal) or principal.workspace != self.repo.workspace:
            return False
        self.repo.verify()
        doc = self.repo._read(self._policy_id(memory_id))
        self.repo.verify()
        if doc is None:
            return False
        row = doc['_source']
        payload = row['payload']
        policy = payload.get('policy')
        if (row['status'] != 'pending' or payload.keys() != {'binding', 'policy'}
                or payload.get('binding') != binding or not _valid_policy(policy)):
            return False
        if row['revision'] == 1:
            if row['create_digest'] != _digest(payload):
                return False
        else:
            latest = row['audit'][-1]
            if latest['operation'] != 'update' or latest['digest'] != _digest(['update', payload, None]):
                return False
        if policy['visibility'] in ('private', 'agent') and (
                (principal.agent, principal.deployment) != (policy['owner_agent'], policy['owner_deployment'])):
            return False
        return support_decision(dict(policy, status='active', category=category),
                                threshold=self._support_threshold).supported

    def _authorize(self, principal, write):
        if principal is not None:
            CredentialRegistry.require(principal, 'read-write' if write else 'agent', self.repo.workspace)

    def bsc_put_association(self, subject, relation, value, role=None, memory_id=None, dimensions=8192, expires_at=None, request_id=None, principal=None):
        self._authorize(principal, True)
        for v, n, size in ((subject, 'subject', 256), (relation, 'relation', 256), (value, 'value', 4096)):
            _text(v, n, size)
        if role is not None:
            _text(role, 'role', 256)
        _dimensions(dimensions)
        vector = holographic.bind(holographic.bind(holographic.atomic('index-subject:' + subject, dimensions), holographic.atomic('index-relation:' + relation, dimensions)), holographic.atomic('index-value:' + value, dimensions))
        if role is not None:
            vector = holographic.bind(vector, holographic.atomic('index-role:' + role, dimensions))
        args = dict(subject=subject, relation=relation, value=value, role=role, memory_id=memory_id, dimensions=dimensions, expires_at=expires_at)
        return self._put('association', args, vector, request_id, principal)

    def bsc_put_sequence(self, items, memory_id=None, dimensions=8192, expires_at=None, request_id=None, principal=None):
        self._authorize(principal, True)
        self._items(items)
        _dimensions(dimensions)
        vector = holographic.encode_sequence(items, dimensions=dimensions)
        return self._put('sequence', dict(items=items, memory_id=memory_id, dimensions=dimensions, expires_at=expires_at), vector, request_id, principal)

    @staticmethod
    def _items(items):
        if not isinstance(items, list) or not 1 <= len(items) <= 256:
            raise ValueError('expected 1 through 256 strings')
        for item in items:
            _text(item, 'item', 4096)

    def _linked_source(self, memory_id):
        if self.authority is None:
            raise NotImplementedError('linked sources require an OpenSearch authority')
        _text(memory_id, 'memory_id', 256)
        authority = self.authority
        authority.verify()
        doc = authority._read(memory_id)
        authority.verify()
        if doc is None or not authority._current(doc, memory_id):
            raise ValueError('linked memory not available')
        source = doc['_source']
        now = datetime.now(timezone.utc).isoformat()
        # SQLite candidate policy excludes the exact canary source even when
        # a projection was already bound to its content.
        if source['source'] == 'canary' or not authority._not_expired(source, now=now):
            raise ValueError('linked memory not available')
        clock = instant_value(now)
        start = instant_value(source.get('valid_from'))
        end = source.get('valid_to')
        stop = instant_value(end)
        if (clock is None or start is None or start > clock
                or (end is not None and (stop is None or stop <= clock))):
            raise ValueError('linked memory not currently valid')
        binding = {'authority': list(authority._pin), 'revision': source['revision'],
                   'content_sha256': hashlib.sha256(source['content'].encode()).hexdigest()}
        return binding, source['category']

    def _source_binding(self, memory_id, principal):
        binding, category = self._linked_source(memory_id)
        if self.strict_sources and not self._source_admitted(memory_id, binding, category, principal):
            raise ValueError('linked memory not available')
        return binding

    def _eligible(self, row, principal):
        payload = row['payload']
        if payload.get('strict_source') and not self.strict_sources:
            return False
        expiry = payload['args'].get('expires_at')
        if expiry is not None:
            instant = instant_value(expiry)
            if instant is None or instant <= instant_value(datetime.now(timezone.utc).isoformat()):
                return False
        memory_id = payload['args'].get('memory_id')
        if memory_id is None:
            return payload.get('binding') is None
        try:
            return payload.get('binding') == self._source_binding(memory_id, principal)
        except (ValueError, NotImplementedError):
            return False

    def _current(self, row, principal):
        self.repo.verify()
        doc = self.repo._read(row['resource_id'])
        self.repo.verify()
        return (doc is not None and doc['_source'] == row and row['revision'] == 1
                and row['status'] == 'pending' and row['create_digest'] == _digest(row['payload'])
                and self._eligible(row, principal))

    def _rows(self, principal=None):
        repo = self.repo
        repo.verify()
        rows = []
        previous = ''
        while True:
            body = {'size': 500, 'track_total_hits': False,
                    'query': {'bool': {'filter': [{'term': {k: v}} for k, v in repo.scope.items()] + [{'prefix': {'resource_id': 'bsc-'}}]}},
                    'sort': [{'resource_id': 'asc'}], '_source': ['resource_id', 'namespace', 'workspace']}
            if previous:
                body['search_after'] = [previous]
            result = repo.backend._request('POST', '/_search?allow_partial_search_results=false', body)
            envelope = result.get('hits') if isinstance(result, dict) else None
            hits = envelope.get('hits') if isinstance(envelope, dict) else None
            if (not complete_search_execution(result) or not isinstance(hits, list)
                    or len(hits) > body['size']):
                raise RuntimeError('incomplete BSC search')
            for hit in hits:
                src = hit.get('_source', {})
                ident = src.get('resource_id')
                if (not isinstance(ident, str) or not ident.startswith('bsc-') or ident <= previous
                        or hit.get('sort') != [ident] or hit.get('_index') != repo.backend.index
                        or hit.get('_id') != repo._doc_id(ident)
                        or any(src.get(k) != v for k, v in repo.scope.items())):
                    raise RuntimeError('BSC search scope mismatch')
                previous = ident
                doc = repo._read(ident)
                if doc is None:
                    continue
                row = doc['_source']
                if row['revision'] != 1 or row['status'] != 'pending' or row['create_digest'] != _digest(row['payload']):
                    continue
                if self._eligible(row, principal):
                    rows.append(row)
            if len(hits) < body['size']:
                break
        repo.verify()
        return rows

    def bsc_query_association(self, subject, relation, candidates, role=None, dimensions=8192, principal=None):
        self._authorize(principal, False)
        _text(subject, 'subject', 256)
        _text(relation, 'relation', 256)
        if role is not None:
            _text(role, 'role', 256)
        self._items(candidates)
        _dimensions(dimensions)
        sr = holographic.bind(holographic.atomic('index-subject:' + subject, dimensions), holographic.atomic('index-relation:' + relation, dimensions))
        if role is not None:
            sr = holographic.bind(sr, holographic.atomic('index-role:' + role, dimensions))
        scores = {}
        proposed = []
        for row in self._rows(principal):
            p, a = row['payload'], row['payload']['args']
            if p['kind'] != 'association' or any(a.get(k) != v for k, v in {'subject': subject, 'relation': relation, 'role': role, 'dimensions': dimensions}.items()):
                continue
            recovered = holographic.bind(int(p['vector_hex'], 16), sr)
            scored = [(c, holographic.similarity(recovered, holographic.atomic('index-value:' + c, dimensions), dimensions)) for c in candidates]
            proposed.append((row, scored))
        for row, scored in proposed:
            if self._current(row, principal):
                for c, score in scored:
                    scores[c] = max(scores.get(c, -1.0), score)
        return sorted(scores.items(), key=lambda pair: -pair[1])

    def bsc_query_sequence(self, sequence, dimensions=8192, principal=None):
        self._authorize(principal, False)
        self._items(sequence)
        _dimensions(dimensions)
        query = holographic.encode_sequence(sequence, dimensions=dimensions)
        proposed = []
        for row in self._rows(principal):
            p, a = row['payload'], row['payload']['args']
            if p['kind'] != 'sequence' or a.get('dimensions') != dimensions:
                continue
            score = holographic.similarity(query, int(p['vector_hex'], 16), dimensions)
            proposed.append((row, {'id': row['resource_id'], 'score': score, 'items': a['items'], 'memory_id': a['memory_id'], 'created_at': row['created_at']}))
        results = [result for row, result in proposed if self._current(row, principal)]
        return sorted(results, key=lambda r: -r['score'])

    def _put(self, kind, args, vector, request_id, principal):
        binding = self._source_binding(args['memory_id'], principal) if args['memory_id'] is not None else None
        if args['expires_at'] is not None:
            _text(args['expires_at'], 'expires_at', 128)
            if instant_value(args['expires_at']) is None:
                raise ValueError('invalid expires_at')
        if request_id is not None:
            _text(request_id, 'request_id', 128)
        actor = [getattr(principal, key, None) for key in ('agent', 'deployment', 'workspace')]
        key = request_id or uuid.uuid4().hex
        ident = 'bsc-' + _digest([key])
        payload = {'kind': kind, 'args': args, 'actor': actor, 'binding': binding, 'vector_hex': f"{vector:0{args['dimensions'] // 4}x}"}
        if self.strict_sources and binding is not None:
            # A default-mode instance must not expose links created in strict mode.
            payload['strict_source'] = True
        aggregate = self.repo.create(ident, payload, request_id=key)
        if aggregate['payload'] != payload or aggregate['revision'] != 1:
            raise AggregateConflict('invalid projection replay')
        return self._public(aggregate)

    def _public(self, aggregate):
        payload = aggregate['payload']
        args = payload['args']
        result = {'id': aggregate['resource_id'], **self.repo.scope, 'version': 1, 'kind': payload['kind'], **args, 'vector_hex': payload['vector_hex'], 'status': 'active'}
        if payload['kind'] == 'sequence':
            result['sequence_json'] = json.dumps(args['items'])
        return result