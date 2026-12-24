"""Opt-in current, point-in-time and interval retrieval attribution for OpenSearch authority.

Hook contract: construct with the app's initialized OpenSearchAuthority, a
separate NativeOpenSearchVectorStore targeting a dedicated concrete index,
and a durable, random 32-byte operator key kept outside both indices. Call
initialize() explicitly to provision or verify, or verify() for read-only
readiness. Do not construct/register a hook when attribution is disabled.
The HTTP CLI takes --authority-attribution-index and
--authority-attribution-key-file together with a native credential registry.
Keep the operator-provisioned raw key file private to the server user (e.g.
0600 in a trusted directory). The CLI never creates or rewrites this file.

Dispatch retrieve() as a write, only after authentication, write-role and
scope admission. Pass a server-derived Identity (stable agent/deployment,
matching workspace), never a caller-supplied actor or scope. Forward only
query, limit, negative, event and as_of; don't log arguments or result bodies. The
query still goes to the configured native recall/embedding path. Content and
source in the returned evidence are untrusted data, not diagnostics. Keep the
same key across restarts: the index refuses a different key or authority UUID.

Dispatch attribution_feedback() as a write and attribution_receipt() and
feedback_receipt() as owner-only metadata reads, using the same server-derived
Identity after role and scope admission. Receipt IDs are not bearer tokens.
Do not log query, note, request ID, or receipt IDs. Feedback is an explicit
claim, not a learning-stream update, rehearsal, or proof of delivery.

Native recall does not implement SQLite visibility/provenance/conflict
resolution. Retrieval serves eligible current or point-in-time revisions with
single-record query coverage, not interval, expansion, or prefetch results.
Receipt reads and feedback address historical metadata, not memory content.
There is no receipt purge. Each immutable record commits independently; a
failed batch or a revision changed during commit can leave metadata without a
delivered result. Readback is not a lock or a cross-record transaction.
Legacy records lack a verifiable owner and cannot be read or receive feedback
until a fresh, eligible retrieve reissues the same handle in the owned format.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import stat
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from uuid import uuid4

from palimpsest import opensearch_authority
from palimpsest.identity import Identity
from palimpsest.native_search_backends import _index_name
from palimpsest.opensearch_aggregate import AggregateConflict, OpenSearchAggregate, _digest
from palimpsest.opensearch_authority import _ID, _MAX_QUERY_SIZE, OpenSearchAuthority, _string
from palimpsest.retrieval import RequestQuerySupport, negative_match
from palimpsest.temporal import aware_timestamp, iso, overlap_bounds

POLICY_VERSION = 'opensearch-retrieval-attribution-v1'
_EVENTS = ('supplied', 'used', 'cited', 'contradicted')
_BINDING_FIELDS = ('revision', 'updated_at', 'content', 'source', 'category')
_RECEIPT_ID = re.compile(r'[0-9a-f]{64}\Z')
_EVENT_FIELDS = {'policy_version', 'memory_id', 'memory_revision', 'event'}
_POINT_EVENT_FIELDS = _EVENT_FIELDS | {'as_of'}
_INTERVAL_EVENT_FIELDS = _EVENT_FIELDS | {'overlap_start', 'overlap_end'}
_FEEDBACK_FIELDS = {'attribution_key', 'usefulness', 'factuality', 'note_commitment'}


@dataclass(frozen=True)
class AttributionRecoveryBinding:
    """Explicit operator-supplied pins for an already verified private restore."""

    source_authority: tuple[str, str]
    source_receipts_name: str
    target_authority: tuple[str, str]
    target_receipts: tuple[str, str]

    def __post_init__(self):
        for pin in (self.source_authority, self.target_authority, self.target_receipts):
            if (type(pin) is not tuple or len(pin) != 2
                    or any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value)
                           or value == '_na_' for value in pin)):
                raise ValueError('invalid attribution recovery identity')
        if _index_name(self.source_receipts_name) != self.source_receipts_name:
            raise ValueError('invalid attribution recovery source index')


class _ReceiptNotFound(Exception):
    pass


def _is_receipt_id(value):
    return isinstance(value, str) and _RECEIPT_ID.fullmatch(value) is not None


def _scalar_text(value, field):
    # ASCII JSON encodes a lone UTF-16 surrogate pair the same way as the
    # corresponding scalar. Refuse surrogates before keying owner/request data.
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError(f'invalid {field}') from None
    return value


def _signal(value, field):
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError(f'{field} must be 0..1')
    return float(value) or 0.0


def _commit(key, *parts):
    message = json.dumps([POLICY_VERSION, *parts], ensure_ascii=True,
                         sort_keys=True, separators=(',', ':'))
    return hmac.new(key, message.encode('ascii'), hashlib.sha256).hexdigest()


@contextmanager
def _receipt_operation(conflict):
    try:
        yield
    except _ReceiptNotFound:
        raise ValueError('attribution receipt not found') from None
    except AggregateConflict:
        raise AggregateConflict(conflict) from None
    except Exception:
        # Backends and embedders can report arbitrary input or stored text.
        raise RuntimeError('attribution unavailable or outcome unconfirmed') from None


class _AttributionIndex(OpenSearchAggregate):
    def __init__(self, backend, authority, key_binding, *, recovery=None):
        super().__init__(backend, authority.namespace, authority.workspace)
        self.authority = authority
        self.key_binding = key_binding
        self.recovery = recovery

    def _mapping(self):
        mapping = super()._mapping()
        cluster, index = (self.recovery.source_authority if self.recovery is not None else
                          self.authority._pin)  # Verified before using this repository.
        mapping['_meta'].update(purpose=POLICY_VERSION, key_binding=self.key_binding,
                                authority_cluster_uuid=cluster, authority_index_uuid=index)
        return mapping


def load_attribution_configuration(index, key_file, *, authority_index, reserved_indexes=()):
    """Preflight the concrete receipt index and operator key without touching OpenSearch."""
    index = _index_name(index)
    if index in (authority_index, authority_index + '-bsc', *reserved_indexes):
        raise ValueError('configure a distinct attribution index')
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        with os.fdopen(os.open(key_file, flags), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size != 32):
                raise ValueError()
            key = stream.read(33)
            after = os.fstat(stream.fileno())
            if len(key) != 32 or after.st_ctime_ns != info.st_ctime_ns:
                raise ValueError()
    except (OSError, ValueError):
        raise ValueError('attribution requires an operator-owned private raw 32-byte key file') from None
    return index, key


def resolve_attribution_revision(attribution_service, attribution_id, *, principal):
    """Resolve a retrieval receipt to exact retained metadata, never retrieval evidence.

    This is a metadata lookup, not a new retrieval. Receipt and authority reads
    are separate indexes and are not an atomic snapshot.
    """
    attribution_service._require_live()
    event = attribution_service.attribution_receipt(attribution_id, principal=principal)
    from palimpsest.opensearch_revision import select_retained_revision

    metadata = select_retained_revision(attribution_service.authority, event['memory_id'], event['revision'])
    if (metadata['id'] != event['memory_id'] or metadata['revision'] != event['revision']):
        raise RuntimeError('attribution revision readback mismatch')
    if attribution_service.attribution_receipt(attribution_id, principal=principal) != event:
        raise RuntimeError('attribution receipt changed during revision lookup')
    result = {key: metadata[key] for key in (
        'id', 'revision', 'updated_at', 'category', 'status', 't_valid', 't_invalid', 'content_sha256',
    )}
    return {**result, 'attribution_id': event['id'], 'namespace': event['namespace'], 'workspace': event['workspace']}


class OpenSearchRetrievalAttribution:
    """Persist minimal receipts; re-run and revalidate recall even on replay."""

    @classmethod
    def for_index(cls, authority: OpenSearchAuthority, index: str, key: bytes):
        """Use the authority's native transport and a separately configured index."""
        backend = copy(authority.backend)
        backend.index = _index_name(index)
        return cls(authority, backend, key=key)

    @classmethod
    def for_recovery(cls, authority: OpenSearchAuthority, backend, *, key: bytes,
                     binding: AttributionRecoveryBinding):
        """Read owner-bound receipt metadata only; never enable retrieval or writes.

        The operator must verify the snapshot and supply its original identity
        and the exact restored identities out of band. Do not infer them from
        untrusted mapping metadata, and do not wire this to a serving listener.
        """
        if not isinstance(binding, AttributionRecoveryBinding):
            raise ValueError('explicit attribution recovery binding required')
        return cls(authority, backend, key=key, _recovery=binding)

    @classmethod
    def for_recovery_index(cls, authority: OpenSearchAuthority, index: str, *, key: bytes,
                           binding: AttributionRecoveryBinding):
        backend = copy(authority.backend)
        backend.index = _index_name(index)
        return cls.for_recovery(authority, backend, key=key, binding=binding)

    def __init__(self, authority: OpenSearchAuthority, backend, *, key: bytes,
                 _recovery: AttributionRecoveryBinding | None = None):
        if backend.index == authority.backend.index:
            raise ValueError('attribution requires a separate index')
        if type(key) is not bytes or len(key) != 32:
            raise ValueError('attribution requires a durable 32-byte key')
        self.authority = authority
        self.namespace, self.workspace = authority.namespace, authority.workspace
        self._key = key
        self._recovery = _recovery
        original_name = backend.index if _recovery is None else _recovery.source_receipts_name
        binding = _commit(key, 'index-key', self.namespace, self.workspace, original_name)
        self._index = _AttributionIndex(backend, authority, binding, recovery=_recovery)

    def _require_live(self):
        if self._recovery is not None:
            raise ValueError('attribution recovery is read-only receipt metadata')

    def initialize(self):
        self._require_live()
        try:
            self.authority.verify()
            self._index.initialize()
        except Exception:
            raise RuntimeError('attribution index initialization failed') from None

    def verify(self):
        try:
            self.authority.verify()
            recovery = self._recovery
            if recovery is not None and (self.authority._pin != recovery.target_authority
                    or recovery.source_authority == recovery.target_authority
                    or recovery.target_authority[0] != recovery.target_receipts[0]):
                raise ValueError('attribution recovery authority identity mismatch')
            self._index.verify()
            if recovery is not None and self._index._pin != recovery.target_receipts:
                raise ValueError('attribution recovery receipt index identity mismatch')
        except Exception:
            raise RuntimeError('attribution index or authority verification failed') from None

    def _actor(self, principal):
        if not isinstance(principal, Identity) or principal.workspace != self.workspace:
            raise ValueError('attribution principal scope mismatch')
        return [_scalar_text(_string(value, field, 128), field) for value, field in
                ((principal.agent, 'principal agent'), (principal.deployment, 'principal deployment'))]

    def _scoped_commit(self, domain, *parts):
        identity = (self.authority._pin if self._recovery is None else self._recovery.source_authority)
        return _commit(self._key, domain, self.namespace, self.workspace, identity, *parts)

    def _storage_key(self, kind, actor, receipt_id):
        return self._scoped_commit('receipt-storage', kind, actor, receipt_id)

    def _seal(self, storage_key, fields):
        return self._scoped_commit('receipt-seal', storage_key, fields)

    def _create_receipt(self, storage_key, fields):
        self._require_live()
        payload = {**fields, 'seal': self._seal(storage_key, fields)}
        saved = self._index.create(storage_key, payload, request_id=storage_key)
        if (saved['revision'] != 1 or saved['status'] != 'pending'
                or _digest(saved['payload']) != _digest(payload)):
            raise AggregateConflict('attribution receipt does not match')

    def _read_receipt(self, storage_key, *allowed):
        doc = self._index._read(storage_key)
        self.verify()
        if doc is None:
            raise _ReceiptNotFound
        row = doc['_source']
        payload = row['payload']
        seal = payload.get('seal')
        fields = {field: value for field, value in payload.items() if field != 'seal'}
        if (row['revision'] != 1 or row['status'] != 'pending'
                or row['create_request_id'] != storage_key or row['create_digest'] != _digest(payload)
                or not any(fields.keys() == schema for schema in allowed) or not _is_receipt_id(seal)
                or not hmac.compare_digest(seal, self._seal(storage_key, fields))):
            raise RuntimeError('invalid attribution receipt')
        return fields

    def _read_event(self, storage_key, attribution_id):
        fields = self._read_receipt(storage_key, _EVENT_FIELDS, _POINT_EVENT_FIELDS, _INTERVAL_EVENT_FIELDS)
        memory_id, revision = fields['memory_id'], fields['memory_revision']
        if (fields['policy_version'] != POLICY_VERSION or fields['event'] not in _EVENTS
                or not isinstance(memory_id, str) or not _ID.fullmatch(memory_id)
                or type(revision) is not int or revision < 1):
            raise RuntimeError('invalid attribution event')
        result = {'id': attribution_id, 'namespace': self.namespace, 'workspace': self.workspace,
                  'memory_id': memory_id, 'revision': revision, 'event': fields['event']}
        if 'as_of' in fields:
            if iso(aware_timestamp(fields['as_of'], 'as_of')) != fields['as_of']:
                raise RuntimeError('invalid attribution selector')
            result['as_of'] = fields['as_of']
        if 'overlap_start' in fields:
            bounds = self._canonical_bounds(fields['overlap_start'], fields['overlap_end'])
            result['overlap_start'], result['overlap_end'] = bounds
        return result

    @staticmethod
    def _canonical_bounds(start, end):
        if start is None and end is None:
            raise ValueError('overlap_start or overlap_end is required')
        left = iso(aware_timestamp(start, 'overlap_start')) if start is not None else None
        right = iso(aware_timestamp(end, 'overlap_end')) if end is not None else None
        if left is not None and right is not None and left >= right:
            raise ValueError('overlap_start must precede overlap_end')
        return left, right

    def attribution_receipt(self, attribution_id: str, *, principal: Identity) -> dict:
        """Read the owner's event metadata, not the historical memory or query."""
        actor = self._actor(principal)
        if not _is_receipt_id(attribution_id):
            raise ValueError('invalid attribution id')
        with _receipt_operation('attribution replay conflict'):
            self.verify()
            return self._read_event(self._storage_key('event', actor, attribution_id), attribution_id)

    def attribution_feedback(self, attribution_id: str, usefulness: float | None = None,
                             factuality: float | None = None, note: str = '',
                             request_id: str | None = None, *, principal: Identity) -> dict:
        """Commit one feedback claim; exact owner/request replay returns the same receipt.

        A supplied request ID is bound to this attribution and these signals
        and note for this owner. Without one, each call creates a new claim.
        The note is compared by keyed commitment, never stored or returned.
        """
        self._require_live()
        actor = self._actor(principal)
        if not _is_receipt_id(attribution_id):
            raise ValueError('invalid attribution id')
        usefulness = _signal(usefulness, 'usefulness')
        factuality = _signal(factuality, 'factuality')
        if not isinstance(note, str) or len(note) > 4096 or '\x00' in note:
            raise ValueError('invalid feedback note')
        _scalar_text(note, 'feedback note')
        if request_id is not None:
            _scalar_text(_string(request_id, 'request id', 256), 'request id')
        with _receipt_operation('attribution feedback replay conflict'):
            self.verify()
            parent = self._storage_key('event', actor, attribution_id)
            event = self._read_event(parent, attribution_id)
            feedback_id = self._scoped_commit('feedback-id', actor,
                                              ['automatic', uuid4().hex] if request_id is None
                                              else ['explicit', request_id])
            storage_key = self._storage_key('feedback', actor, feedback_id)
            fields = {'attribution_key': parent, 'usefulness': usefulness, 'factuality': factuality,
                      'note_commitment': self._scoped_commit('feedback-note', storage_key, note)}
            self._create_receipt(storage_key, fields)
            try:
                if (self._read_receipt(storage_key, _FEEDBACK_FIELDS) != fields
                        or self._read_event(parent, attribution_id) != event):
                    raise RuntimeError('feedback readback changed')
            except _ReceiptNotFound:
                raise RuntimeError('feedback readback incomplete') from None
            return self._public_feedback(event, feedback_id, fields)

    def _public_feedback(self, event, feedback_id, fields):
        return {**{key: event[key] for key in ('namespace', 'workspace', 'memory_id', 'revision')},
                'id': feedback_id, 'attribution_id': event['id'],
                'usefulness': fields['usefulness'], 'factuality': fields['factuality']}

    def feedback_receipt(self, attribution_id: str, feedback_id: str, *, principal: Identity) -> dict:
        """Read an owned feedback receipt linked to the specified owned event."""
        actor = self._actor(principal)
        if not _is_receipt_id(attribution_id) or not _is_receipt_id(feedback_id):
            raise ValueError('invalid attribution or feedback id')
        with _receipt_operation('attribution feedback replay conflict'):
            self.verify()
            parent = self._storage_key('event', actor, attribution_id)
            event = self._read_event(parent, attribution_id)
            fields = self._read_receipt(self._storage_key('feedback', actor, feedback_id), _FEEDBACK_FIELDS)
            if fields['attribution_key'] != parent:
                raise _ReceiptNotFound
            return self._public_feedback(event, feedback_id, fields)

    def retrieve(self, query: str, limit: int = 5, *, principal: Identity,
                 negative: list[str] | None = None, event: str = 'supplied', as_of: str | None = None,
                 overlap_start: str | None = None, overlap_end: str | None = None) -> dict:
        """Attribute at most 20 current, point-in-time or interval results; event labels are caller claims.

        No query, negative terms, candidate diagnostics, or content is stored
        in receipts. IDs are keyed per scope, actor, exact query, memory
        revision and event. Replay reuses only still-eligible receipts; the
        current result set and ranking can change. No delivery/use is inferred.
        """
        self._require_live()
        actor = self._actor(principal)
        _scalar_text(_string(query, 'query', _MAX_QUERY_SIZE), 'query')
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('attribution limit must be 1 through 20')
        if not isinstance(event, str) or event not in _EVENTS:
            raise ValueError('invalid attribution event')
        if negative is not None and (type(negative) is not list or len(negative) > 16):
            raise ValueError('invalid attribution negative constraints')
        excluded = tuple(_string(term, 'negative constraint', 256) for term in (negative or ()))
        selector = iso(aware_timestamp(as_of, 'as_of')) if as_of is not None else None
        try:
            bounds = overlap_bounds(overlap_start, overlap_end, as_of=as_of)
        except (ValueError, OverflowError):
            raise ValueError('overlap_start and overlap_end must be valid ISO 8601 timestamps '
                             'with overlap_start before overlap_end') from None
        bounds = self._canonical_bounds(*bounds) if bounds is not None else None

        with _receipt_operation('attribution replay conflict'):
            self.verify()
            if bounds is not None:
                results = self._retrieve_interval(query, limit, actor, excluded, event, bounds)
            elif selector is not None:
                results = self._retrieve_point(query, limit, actor, excluded, event, selector)
            else:
                results = self._retrieve(query, limit, actor, excluded, event)
        return {'attributions': results, 'abstained': not results,
                'abstention_type': None if results else 'unsupported',
                'lifecycle_events': list(_EVENTS),
                **({'as_of': selector} if selector is not None else {}),
                **({'overlap_start': bounds[0], 'overlap_end': bounds[1]} if bounds is not None else {})}

    def _current(self, ids):
        if not ids:
            return {}
        self.authority.verify()
        docs = self.authority._recall_docs(ids)
        self.authority.verify()
        observed = opensearch_authority._now()
        current = {}
        for ident, doc in zip(ids, docs, strict=True):
            if self.authority._current_hybrid_eligible(doc, ident, prefetch=False, observed=observed):
                row = self.authority._public(ident, doc['_source'])
                current[ident] = (row, doc['_seq_no'], doc['_primary_term'])
        return current

    def _retrieve_point(self, query, limit, actor, negative, event, selector):
        candidates = self.authority.search(query, limit=limit, as_of=selector)
        if not isinstance(candidates, list) or len(candidates) > limit:
            raise RuntimeError('invalid attribution candidate window')
        support = RequestQuerySupport(query, prepare=True)
        support_query = support.query
        pending = []
        seen = set()
        for row in candidates:
            ident, revision = row['id'], row['revision']
            if ((ident, revision) in seen or row['namespace'] != self.namespace
                    or row['workspace'] != self.workspace or row['status'] != 'active'):
                raise RuntimeError('invalid point attribution candidate identity')
            seen.add((ident, revision))
            score, content = row['score'], row['content']
            if (type(score) not in (float, int) or not math.isfinite(score)
                    or not support.decision(support_query, [content]).supported
                    or negative_match(content, negative)):
                continue
            digest = hashlib.sha256(content.encode('utf-8')).hexdigest()
            confirmed = self.authority._read_temporal_revision(ident, revision, digest, as_of=selector)
            if confirmed is None or any(row.get(key) != value for key, value in confirmed.items()):
                continue
            receipt = self._scoped_commit('point-event', actor, query, ident, revision, event, selector)
            fields = {'policy_version': POLICY_VERSION, 'memory_id': ident, 'memory_revision': revision,
                      'event': event, 'as_of': selector}
            self._create_receipt(self._storage_key('event', actor, receipt), fields)
            pending.append((row, digest, receipt))

        if pending:
            self._index.verify()
        results = []
        for row, digest, receipt in pending:
            ident, revision = row['id'], row['revision']
            confirmed = self.authority._read_temporal_revision(ident, revision, digest, as_of=selector)
            if confirmed is None or any(row.get(key) != value for key, value in confirmed.items()):
                continue
            citation = {'namespace': self.namespace, 'workspace': self.workspace,
                        'memory_id': ident, 'revision': revision}
            results.append({'id': ident, 'score': row['score'],
                            **{field: confirmed[field] for field in ('content', 'source', 'category')},
                            'citation': citation, 'attribution': {**citation, 'id': receipt, 'event': event,
                                                                   'as_of': selector}})
        return results

    def _retrieve_interval(self, query, limit, actor, negative, event, bounds):
        start, end = bounds
        candidates = self.authority.search(query, limit=limit, overlap_start=start, overlap_end=end)
        if not isinstance(candidates, list) or len(candidates) > limit:
            raise RuntimeError('invalid interval attribution candidate window')
        support = RequestQuerySupport(query, prepare=True)
        support_query = support.query
        pending = []
        seen = set()
        for row in candidates:
            ident, revision = row['id'], row['revision']
            if ((ident, revision) in seen or row['namespace'] != self.namespace
                    or row['workspace'] != self.workspace or row['status'] != 'active'):
                raise RuntimeError('invalid interval attribution candidate identity')
            seen.add((ident, revision))
            score, content = row['score'], row['content']
            if (type(score) not in (float, int) or not math.isfinite(score)
                    or not support.decision(support_query, [content]).supported
                    or negative_match(content, negative)):
                continue
            digest = hashlib.sha256(content.encode('utf-8')).hexdigest()
            confirmed = self.authority._read_temporal_revision(
                ident, revision, digest, overlap_start=start, overlap_end=end)
            if confirmed is None or any(row.get(key) != value for key, value in confirmed.items()):
                continue
            receipt = self._scoped_commit('interval-event', actor, query, ident, revision,
                                          event, start, end)
            fields = {'policy_version': POLICY_VERSION, 'memory_id': ident,
                      'memory_revision': revision, 'event': event,
                      'overlap_start': start, 'overlap_end': end}
            self._create_receipt(self._storage_key('event', actor, receipt), fields)
            pending.append((row, digest, receipt))

        if pending:
            self._index.verify()
        results = []
        for row, digest, receipt in pending:
            ident, revision = row['id'], row['revision']
            confirmed = self.authority._read_temporal_revision(
                ident, revision, digest, overlap_start=start, overlap_end=end)
            if confirmed is None or any(row.get(key) != value for key, value in confirmed.items()):
                continue
            citation = {'namespace': self.namespace, 'workspace': self.workspace,
                        'memory_id': ident, 'revision': revision}
            results.append({'id': ident, 'score': row['score'],
                            **{field: confirmed[field] for field in ('content', 'source', 'category')},
                            'citation': citation, 'attribution': {**citation, 'id': receipt,
                                                                   'event': event,
                                                                   'overlap_start': start,
                                                                   'overlap_end': end}})
        return results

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

        support = RequestQuerySupport(query, prepare=True)
        support_query = support.query
        pending = {}
        for ident, binding in self._current(list(ranked)).items():
            row = binding[0]
            hit = ranked[ident]
            score = hit.get('score')
            if (any(hit.get(field) != row[field] for field in (*_BINDING_FIELDS, 'namespace', 'workspace', 'status'))
                    or type(score) not in (float, int) or not math.isfinite(score)
                    or not support.decision(support_query, [row['content']]).supported
                    or negative_match(row['content'], negative)):
                continue
            receipt = self._scoped_commit('event', actor, query, ident, row['revision'], event)
            fields = {'policy_version': POLICY_VERSION, 'memory_id': ident,
                      'memory_revision': row['revision'], 'event': event}
            self._create_receipt(self._storage_key('event', actor, receipt), fields)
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
