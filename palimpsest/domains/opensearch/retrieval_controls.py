"""Opt-in retrieval controls over an initialized native OpenSearch authority.

Pass a server-derived Identity or Principal after authenticating and authorizing
*each* request, including continuations. This helper is not an auth registry.
Keep one instance per authority per process. Snapshots expire after five
minutes; capacity is 16 per instance and four per owner, without eviction.
They are process-local (no cross-worker/restart continuation) and contain
only IDs, CAS versions, ranking metadata and keyed bindings, not memory text,
raw queries or credentials. On CursorError, discard previous pages and
restart without the cursor if still authorized.

Explicit ``negative`` terms use SQLite attribution's post-admission content
matcher, not OpenSearch query syntax. Ordinary search filters the requested
native window without topping up; pagination filters the native top 20 before
slicing. Pagination is complete only for that bounded native window, not the
corpus. It does not reproduce SQLite ranking, visibility, provenance, freshness,
conflict resolution, relationship witnesses, or exhaustive lexical snapshots.
Explicit ``prefetch=True`` uses the native prefetch category gate during
ranking and snapshot readback. A continuation must repeat the same setting.
Temporal/as-of/overlap, resolve, normalization, typo, diversity and expansion
controls are unsupported (unexpected arguments are rejected).

Work is bounded by native chunk/channel/read sizes and transport timeouts, not
SQLite's VM or request deadline. Revalidation is a live read, not a lock or a
cross-document transaction. Inserts and changes outside the admitted snapshot
do not invalidate it; changed/expired snapshot members require a fresh search.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from threading import Lock

from contracts.operations import AuthorizationError

from palimpsest import opensearch_authority
from palimpsest.identity import Identity
from palimpsest.opensearch_authority import (
    _MAX_QUERY_SIZE,
    OpenSearchAuthority,
    _query_chunks,
    _string,
)
from palimpsest.retrieval import (
    QUERY_SUPPORT_VERSION,
    negative_match,
    normalize_query_support_input,
)
from palimpsest.search_pagination import CursorError
from palimpsest.security import Principal

ORDER_VERSION = 'opensearch-native-snapshot-v1'
NATIVE_WINDOW = 20  # The current authority's public search limit.
TTL_SECONDS = 300
MAX_SNAPSHOTS = 16
MAX_OWNER_SNAPSHOTS = 4
_CURSOR = re.compile(r'([a-f0-9]{32})\.([1-9][0-9]?)\.[a-f0-9]{64}')
_RANK_FIELDS = ('score', 'embedding_score', 'entity_score', 'lexical_rank', 'semantic_rank',
                'bsc_similarity', 'bsc_dimensions', 'native_hms_version', 'native_hms_status', 'retrieval_method')


@dataclass(frozen=True)
class _Item:
    ident: str
    version: tuple[int, int]
    ranks: dict


@dataclass(frozen=True)
class _Snapshot:
    binding: str
    owner: str
    deadline: float
    expires_at: float
    items: tuple[_Item, ...]


class OpenSearchRetrievalControls:
    def __init__(self, authority: OpenSearchAuthority):
        self.authority = authority
        self._key = secrets.token_bytes(32)
        self._snapshots: dict[str, _Snapshot] = {}
        self._lock = Lock()

    def _mac(self, *parts):
        message = json.dumps(parts, ensure_ascii=True, separators=(',', ':')).encode('ascii')
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()

    def _inputs(self, query, limit, negative, principal, max_limit, prefetch):
        if type(prefetch) is not bool:
            raise ValueError('prefetch must be boolean')
        _string(query, 'query', _MAX_QUERY_SIZE)
        if len(query.encode('utf-8')) > 8192:
            raise ValueError('query exceeds 8192 bytes')
        if type(limit) is not int or not 1 <= limit <= max_limit:
            raise ValueError(f'limit must be between 1 and {max_limit}')
        if negative is not None and (type(negative) is not list or len(negative) > 16 or any(
                not isinstance(term, str) or len(term) > 256 or '\x00' in term for term in negative)):
            raise ValueError('invalid negative constraints')
        if not isinstance(principal, (Identity, Principal)) or principal.workspace != self.authority.workspace:
            raise AuthorizationError('retrieval principal scope mismatch')
        identity = tuple(_string(value, 'principal identity', 128) for value in (principal.agent, principal.deployment))
        if isinstance(principal, Principal):
            ident, role, credential = (_string(value, 'principal identity', 128) for value in (
                principal.principal_id, principal.role, principal.credential_id))
            actor, owner = ('registered', ident, *identity, role, credential), ('registered', ident)
        else:
            actor = owner = ('local', *identity)
        return tuple(sorted({term.lower() for term in negative or ()})), actor, owner

    def _binding(self, query, limit, negative, actor, prefetch):
        authority = self.authority
        return self._mac('binding', ORDER_VERSION, QUERY_SUPPORT_VERSION, authority._pin, authority.namespace,
                         authority.workspace, authority.model, query, limit, negative, actor, prefetch)

    def _token(self, ident, offset, binding):
        return f'{ident}.{offset}.{self._mac("cursor", ident, offset, binding)}'

    def _prune(self):
        now = time.monotonic()
        for ident in [key for key, snap in self._snapshots.items() if snap.deadline <= now]:
            del self._snapshots[ident]

    def _read_current(self, ids, prefetch):
        authority = self.authority
        live = {}
        for start in range(0, len(ids), NATIVE_WINDOW):
            batch = ids[start:start + NATIVE_WINDOW]
            docs = authority._recall_docs(batch)
            observed = opensearch_authority._now()
            for ident, doc in zip(batch, docs, strict=True):
                if authority._current_hybrid_eligible(doc, ident, prefetch=prefetch, observed=observed):
                    live[ident] = (authority._public(ident, doc['_source']), (doc['_seq_no'], doc['_primary_term']))
        authority.verify()
        return live

    def _materialize(self, query, window, negative, prefetch):
        # Use the authority's native ranking with its actual hit CAS versions.
        # Public search strips CAS. Preserve its single-chunk truncation and
        # multi-chunk max-score fusion without ever ranking a replacement row.
        support_query = normalize_query_support_input(query)
        chunks = _query_chunks(support_query)
        try:
            runs = [self.authority._search_chunk(chunk, window, prefetch=prefetch) for chunk in chunks]
            if len(runs) == 1:
                ranked = runs[0][:window]
            else:
                best = {}
                for run in runs:
                    for row, version in run:
                        key = (row['id'], version)
                        if key not in best or row['score'] > best[key]['score']:
                            best[key] = row
                ranked = [(row, key[1]) for key, row in best.items()]
                ranked.sort(key=lambda pair: (-pair[0]['score'], pair[0]['id']))
            live = self._read_current(list(dict.fromkeys(row['id'] for row, _ in ranked)), prefetch)
            admitted = []
            for row, version in ranked:
                ident = row['id']
                current = live.get(ident)
                if current is None or current[1] != version:
                    continue
                if len(chunks) > 1 and not self.authority._full_query_supported(support_query, current[0]['content']):
                    continue
                admitted.append((ident, version, row))
                if len(admitted) == window:
                    break
            return tuple(_Item(ident, version, {key: rank[key] for key in _RANK_FIELDS})
                         for ident, version, rank in admitted if not negative_match(live[ident][0]['content'], negative))
        except Exception:
            raise RuntimeError('OpenSearch retrieval controls unavailable') from None

    def _hydrate(self, items, negative, prefetch):
        try:
            live = self._read_current([item.ident for item in items], prefetch)
        except Exception:
            raise RuntimeError('OpenSearch retrieval controls unavailable') from None
        results = []
        for item in items:
            current = live.get(item.ident)
            if (current is None or current[1] != item.version or negative_match(current[0]['content'], negative)):
                raise CursorError('snapshot eligibility or revision changed; restart search')
            results.append({**current[0], **item.ranks})
        return results

    def search(self, query, limit=5, *, principal, negative=None, prefetch=False):
        """Filter the requested native current window, preserving order and scores."""
        excluded, _, _ = self._inputs(query, limit, negative, principal, NATIVE_WINDOW, prefetch)
        return self._hydrate(self._materialize(query, limit, excluded, prefetch), excluded, prefetch)

    def search_page(self, query, limit=20, cursor=None, *, principal, negative=None, prefetch=False):
        """Return a snapshot page or refuse the continuation; never rerank it."""
        excluded, actor, owner = self._inputs(query, limit, negative, principal, 100, prefetch)
        offset = 0
        if cursor is not None:
            match = _CURSOR.fullmatch(cursor) if isinstance(cursor, str) and len(cursor) <= 160 else None
            if match is None:
                raise CursorError('invalid cursor')
            ident, raw_offset = match.groups()
            offset = int(raw_offset)
            binding = self._binding(query, limit, excluded, actor, prefetch)
            if not hmac.compare_digest(cursor, self._token(ident, offset, binding)):
                raise CursorError('invalid cursor or search binding')
            with self._lock:
                self._prune()
                snapshot = self._snapshots.get(ident)
            if (snapshot is None or not hmac.compare_digest(snapshot.binding, binding)
                    or offset >= len(snapshot.items) or offset % limit):
                raise CursorError('invalid or expired snapshot; restart search')
            results = self._hydrate(snapshot.items, excluded, prefetch)
            if time.monotonic() >= snapshot.deadline:
                raise CursorError('snapshot expired; restart search')
        else:
            items = self._materialize(query, NATIVE_WINDOW, excluded, prefetch)
            results = self._hydrate(items, excluded, prefetch)
            ident = secrets.token_hex(16)
            binding = self._binding(query, limit, excluded, actor, prefetch)
            owner_key = self._mac('owner', owner)
            snapshot = _Snapshot(binding, owner_key, time.monotonic() + TTL_SECONDS, time.time() + TTL_SECONDS, items)
            with self._lock:
                self._prune()
                if len(items) > limit:
                    if (len(self._snapshots) >= MAX_SNAPSHOTS or
                            sum(snap.owner == owner_key for snap in self._snapshots.values()) >= MAX_OWNER_SNAPSHOTS):
                        raise CursorError('snapshot capacity unavailable; retry after expiry')
                    self._snapshots[ident] = snapshot
        end = min(offset + limit, len(results))
        return {'results': results[offset:end],
                'snapshot_transition': 'new_snapshot' if cursor is None else 'continuation',
                'next_cursor': self._token(ident, end, binding) if end < len(results) else None,
                'snapshot_expires_at': snapshot.expires_at, 'snapshot_result_count': len(results),
                'candidate_window': 'bounded_native_current_results', 'max_snapshot_results': NATIVE_WINDOW,
                'ordering_version': ORDER_VERSION,
                'retrieval_status': 'supported' if results else 'insufficient_evidence',
                'abstention_reason': None if results else 'no_eligible_evidence',
                'retrieval_metadata_version': 'opensearch-retrieval-controls-v1'}
