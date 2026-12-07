"""Opt-in current-revision retrieval attribution for OpenSearch authority.

Hook contract: construct with the app's initialized OpenSearchAuthority, a
separate NativeOpenSearchVectorStore targeting a dedicated concrete index,
and a durable, random 32-byte operator key kept outside both indices. Call
initialize() explicitly to provision or verify, or verify() for read-only
readiness. Do not construct/register a hook when attribution is disabled.

Dispatch retrieve() as a write, only after authentication, write-role and
scope admission. Pass a server-derived Identity (stable agent/deployment,
matching workspace), never a caller-supplied actor or scope. Forward only
query, limit, negative and event; don't log arguments or result bodies. The
query still goes to the configured native recall/embedding path. Content and
source in the returned evidence are untrusted data, not diagnostics. Keep the
same key across restarts: the index refuses a different key or authority UUID.

This is not SQLite's full policy or transaction: native authority does not
implement SQLite visibility/provenance/conflict resolution. Only current,
active, unexpired authority revisions with single-record query coverage are
included. No historical/expansion/prefetch, client IDs, feedback or receipt
purge. Each immutable event is independently committed; a failed batch or a
revision changed during commit can leave metadata without a delivered result.
The last real-time read is not a lock against subsequent authority mutations.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math

from .identity import Identity
from .opensearch_aggregate import AggregateConflict, OpenSearchAggregate
from .opensearch_authority import _ID, _MAX_QUERY_SIZE, OpenSearchAuthority, _string
from .retrieval import RequestQuerySupport, negative_match

POLICY_VERSION = 'opensearch-retrieval-attribution-v1'
_EVENTS = ('supplied', 'used', 'cited', 'contradicted')
_BINDING_FIELDS = ('revision', 'updated_at', 'content', 'source', 'category')


def _commit(key, *parts):
    message = json.dumps([POLICY_VERSION, *parts], ensure_ascii=True, separators=(',', ':'))
    return hmac.new(key, message.encode('ascii'), hashlib.sha256).hexdigest()


class _AttributionIndex(OpenSearchAggregate):
    def __init__(self, backend, authority, key_binding):
        super().__init__(backend, authority.namespace, authority.workspace)
        self.authority = authority
        self.key_binding = key_binding

    def _mapping(self):
        mapping = super()._mapping()
        cluster, index = self.authority._pin  # Verified before using this repository.
        mapping['_meta'].update(purpose=POLICY_VERSION, key_binding=self.key_binding,
                                authority_cluster_uuid=cluster, authority_index_uuid=index)
        return mapping


class OpenSearchRetrievalAttribution:
    """Persist minimal receipts; re-run and revalidate recall even on replay."""

    def __init__(self, authority: OpenSearchAuthority, backend, *, key: bytes):
        if backend.index == authority.backend.index:
            raise ValueError('attribution requires a separate index')
        if type(key) is not bytes or len(key) != 32:
            raise ValueError('attribution requires a durable 32-byte key')
        self.authority = authority
        self.namespace, self.workspace = authority.namespace, authority.workspace
        self._key = key
        binding = _commit(key, 'index-key', self.namespace, self.workspace, backend.index)
        self._index = _AttributionIndex(backend, authority, binding)

    def initialize(self):
        try:
            self.authority.verify()
            self._index.initialize()
        except Exception:
            raise RuntimeError('attribution index initialization failed') from None

    def verify(self):
        try:
            self.authority.verify()
            self._index.verify()
        except Exception:
            raise RuntimeError('attribution index or authority verification failed') from None

    def retrieve(self, query: str, limit: int = 5, *, principal: Identity,
                 negative: list[str] | None = None, event: str = 'supplied') -> dict:
        """Attribute at most 20 current results; event labels are caller claims.

        No query, negative terms, candidate diagnostics, or content is stored
        in receipts. IDs are keyed per scope, actor, exact query, memory
        revision and event. Replay reuses only still-eligible receipts; the
        current result set and ranking can change. No delivery/use is inferred.
        """
        if not isinstance(principal, Identity) or principal.workspace != self.workspace:
            raise ValueError('attribution principal scope mismatch')
        actor = [_string(principal.agent, 'principal agent', 128),
                 _string(principal.deployment, 'principal deployment', 128)]
        _string(query, 'query', _MAX_QUERY_SIZE)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('attribution limit must be 1 through 20')
        if not isinstance(event, str) or event not in _EVENTS:
            raise ValueError('invalid attribution event')
        if negative is not None and (type(negative) is not list or len(negative) > 16):
            raise ValueError('invalid attribution negative constraints')
        excluded = tuple(_string(term, 'negative constraint', 256) for term in (negative or ()))

        try:
            self.verify()
            results = self._retrieve(query, limit, actor, excluded, event)
        except AggregateConflict:
            raise AggregateConflict('attribution replay conflict') from None
        except Exception:
            # Backends and embedders may report arbitrary text; it is not a
            # diagnostic we can safely expose across the hook boundary.
            raise RuntimeError('attribution unavailable or outcome unconfirmed') from None
        return {'attributions': results, 'abstained': not results,
                'abstention_type': None if results else 'unsupported',
                'lifecycle_events': list(_EVENTS)}

    def _current(self, ids):
        if not ids:
            return {}
        self.authority.verify()
        docs = self.authority._recall_docs(ids)
        self.authority.verify()
        current = {}
        for ident, doc in zip(ids, docs, strict=True):
            if self.authority._current(doc, ident) and self.authority._not_expired(doc['_source']):
                row = self.authority._public(ident, doc['_source'])
                current[ident] = (row, doc['_seq_no'], doc['_primary_term'])
        return current

    def _retrieve(self, query, limit, actor, negative, event):
        candidates = self.authority.search(query, limit=limit)
        if not isinstance(candidates, list) or len(candidates) > limit:
            raise RuntimeError('invalid attribution candidate window')
        ranked = {}
        for row in candidates:
            ident = row.get('id') if isinstance(row, dict) else None
            if not isinstance(ident, str) or not _ID.fullmatch(ident) or ident in ranked:
                raise RuntimeError('invalid attribution candidate identity')
            ranked[ident] = row

        support = RequestQuerySupport(query)
        pending = {}
        for ident, binding in self._current(list(ranked)).items():
            row = binding[0]
            hit = ranked[ident]
            score = hit.get('score')
            if (any(hit.get(field) != row[field] for field in (*_BINDING_FIELDS, 'namespace', 'workspace', 'status'))
                    or type(score) not in (float, int) or not math.isfinite(score)
                    or not support.decision(query, [row['content']]).supported
                    or negative_match(row['content'], negative)):
                continue
            receipt = _commit(self._key, 'event', self.namespace, self.workspace, self.authority._pin,
                              actor, query, ident, row['revision'], event)
            payload = {'policy_version': POLICY_VERSION, 'memory_id': ident,
                       'memory_revision': row['revision'], 'event': event}
            saved = self._index.create(receipt, payload, request_id=receipt)
            if (saved['revision'] != 1 or saved['status'] != 'pending'
                    or json.dumps(saved['payload'], sort_keys=True) != json.dumps(payload, sort_keys=True)):
                raise AggregateConflict('attribution receipt does not match')
            pending[ident] = (binding, score, receipt)

        if pending:
            self._index.verify()
        results = []
        for ident, binding in self._current(list(pending)).items():
            before, score, receipt = pending[ident]
            if binding != before:
                continue
            row = binding[0]
            citation = {'namespace': self.namespace, 'workspace': self.workspace,
                        'memory_id': ident, 'revision': row['revision']}
            results.append({**{field: row[field] for field in ('id', 'content', 'source', 'category')},
                            'score': score, 'citation': citation,
                            'attribution': {**citation, 'id': receipt, 'event': event}})
        return results
