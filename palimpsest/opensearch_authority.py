"""OpenSearch-authoritative memory core, with no local database or projection.

Each record is one versioned OpenSearch document. Text, model identity, entity
keys and a normalized vector are committed together. This is deliberately a
bounded core, not an emulation of the larger SQLite Store API.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
from threading import Lock
from urllib.parse import urlsplit
import uuid

from .embedding_provider import RemoteGPUEmbeddingProvider
from .native_hms import score_candidates
from .native_search_backends import NativeOpenSearchVectorStore, WriteConflict, _canonical_field_mapping, native_vector_backend_from_environment
from .store import extract_entities
from .vector_identity import batch_vectors, unit_vector

SCHEMA = 'palimpsest-authority-v1'
PREFIX = 'PALIMPSEST_OPENSEARCH_AUTHORITY_'
_CATEGORIES = frozenset({'general', 'user_pref', 'fact', 'procedure', 'preference'})
_ID = re.compile(r'[a-f0-9]{32,64}\Z')
_MAX_TEXT = 4096
# Keep active documents readable inside the transport's response-size limit.
# Recall and browse do not request this unindexed payload.
_MAX_HISTORY_BYTES = 48 * 1024
_QUERY_CHUNK_SIZE = 1024
_MAX_QUERY_SIZE = 4096  # At most five chunks, each non-final cut consuming at least 819 characters.
_MIN_COSINE = 0.70


def _query_chunks(query):
    if len(query) <= _QUERY_CHUNK_SIZE:
        return [query]
    chunks = []
    remaining = query.strip()
    while len(remaining) > _QUERY_CHUNK_SIZE:
        window = remaining[:_QUERY_CHUNK_SIZE]
        lower = _QUERY_CHUNK_SIZE * 4 // 5
        tail = window[lower:]
        # Prefer paragraph/line breaks, then sentences, then word boundaries.
        cuts = (tail.rfind('\n\n'), tail.rfind('\n'),
                max((match.end() for match in re.finditer(r'[.!?](?=\s)', tail)), default=-1),
                max((match.start() for match in re.finditer(r'\s', tail)), default=-1))
        cut = next((lower + pos for pos in cuts if pos >= 0), _QUERY_CHUNK_SIZE)
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _string(value, name, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or '\x00' in value:
        raise ValueError(f'invalid {name}')
    return value


def _digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


class OpenSearchAuthority:
    def __init__(self, backend, embedder, namespace, workspace):
        self.backend = backend
        self.embedder = embedder
        self.namespace = _string(namespace, 'namespace', 128)
        self.workspace = _string(workspace, 'workspace', 128)
        self.scope = {'namespace': self.namespace, 'workspace': self.workspace}
        self.model = _string(embedder.model_id, 'embedding model', 256)
        self._pin = None
        self._pin_lock = Lock()
        if backend.vector_field != 'vector':
            raise ValueError('authoritative index requires vector field named vector')
        if type(backend.dimension) is not int or not 1 <= backend.dimension <= 4096:
            raise ValueError('authority vector dimension must be 1 through 4096')

    @classmethod
    def from_environment(cls, env, namespace, workspace):
        if env.get('PALIMPSEST_NATIVE_VECTOR_BACKEND'):
            raise ValueError('authoritative OpenSearch does not accept a separate vector backend')
        if not env.get('REMOTE_GPU_EMBEDDING_URL') or not env.get('REMOTE_GPU_EMBEDDING_MODEL'):
            raise ValueError('authoritative OpenSearch requires an explicit embedding endpoint and model')
        env_keys = {'URL', 'INDEX', 'DIMENSION', 'API_KEY', 'USERNAME', 'PASSWORD', 'AUTH_MODE',
                    'CA_FILE', 'TIMEOUT', 'ALLOW_REMOTE'}
        if any(k.startswith(PREFIX) and k[len(PREFIX):] not in env_keys | {'READ_TOKEN', 'WRITE_TOKEN', 'WRITER_LABEL'} for k in env):
            raise ValueError('unknown OpenSearch authority environment setting')
        if any(not env.get(PREFIX + key) for key in ('URL', 'INDEX', 'DIMENSION')):
            raise ValueError('OpenSearch authority requires ' + PREFIX + 'URL, INDEX, and DIMENSION')
        converted = {'PALIMPSEST_NATIVE_VECTOR_' + key: env[PREFIX + key]
                     for key in env_keys if PREFIX + key in env}
        converted['PALIMPSEST_NATIVE_VECTOR_BACKEND'] = 'opensearch'
        try:
            backend = native_vector_backend_from_environment(converted)
        except OSError:
            raise ValueError('cannot read OpenSearch authority TLS trust configuration') from None
        if not isinstance(backend, NativeOpenSearchVectorStore):
            raise ValueError('invalid OpenSearch authority configuration')
        parsed = urlsplit(backend.base_url)
        loopbacks = {'127.0.0.1', '::1', 'localhost'}
        if parsed.path not in ('', '/'):
            raise ValueError('the authority endpoint requires an OpenSearch origin')
        if parsed.hostname not in loopbacks and (parsed.scheme != 'https' or not backend._authorization):
            raise ValueError('the remote authority requires TLS and authenticated credentials')
        embedding_endpoint = urlsplit(env['REMOTE_GPU_EMBEDDING_URL'])
        if embedding_endpoint.hostname not in loopbacks and embedding_endpoint.scheme != 'https':
            raise ValueError('remote embedding requests require TLS')
        return cls(backend, RemoteGPUEmbeddingProvider.from_environment(environ=env), namespace, workspace)

    def _mapping(self):
        fields = {key: {'type': 'keyword'} for key in ('namespace', 'workspace', 'entity_keys',
                  'state', 'category', 'model', 'source', 'creation_digest')}
        fields.update(content={'type': 'text'}, revision={'type': 'integer'},
                      updated_at={'type': 'date'}, history={'type': 'object', 'enabled': False},
                      vector={'type': 'knn_vector', 'dimension': self.backend.dimension,
                              'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'cosinesimil'}})
        return {'dynamic': 'strict', '_meta': {'schema': SCHEMA, 'model': self.model, **self.scope},
                'properties': fields}

    def _check_mapping(self, result, *, allow_legacy=False):
        if not isinstance(result, dict) or set(result) != {self.backend.index}:
            raise ValueError('authority requires one concrete OpenSearch index with the expected schema')
        index = result[self.backend.index]
        mapping = index.get('mappings', {})
        settings = index.get('settings', {}).get('index', {})
        expected = self._mapping()
        fields = dict(mapping.get('properties', {}))
        if 'vector' in fields:
            fields['vector'] = _canonical_field_mapping(fields['vector'])
        legacy_fields = {key: value for key, value in expected['properties'].items() if key != 'history'}
        legacy = fields == legacy_fields
        if (mapping.get('_meta') != expected['_meta'] or mapping.get('dynamic') != 'strict'
                or not (fields == expected['properties'] or legacy)):
            raise ValueError('OpenSearch authority index schema, model or scope does not match')
        derived = settings.get('knn.derived_source.enabled', settings.get('knn.derived_source', {}).get('enabled'))
        if (index.get('aliases') != {} or mapping.get('_routing', {}).get('required')
                or settings.get('knn') not in (True, 'true')
                or derived not in (False, 'false')):
            raise ValueError('OpenSearch authority index settings do not match')
        if legacy and not allow_legacy:
            raise RuntimeError('OpenSearch authority mapping requires --initialize-authority history upgrade')
        return settings.get('uuid'), legacy

    def verify(self):
        index_id, _ = self._check_mapping(self.backend._request('GET', ''))
        root = self.backend._request('GET', '/', root=True)
        cluster_id = root.get('cluster_uuid')
        if root.get('version', {}).get('distribution') != 'opensearch' or any(
                not isinstance(value, str) or not re.fullmatch(r'[\w-]{1,128}', value, re.ASCII)
                or value == '_na_' for value in (index_id, cluster_id)):
            raise ValueError('unverified OpenSearch authority identity')
        with self._pin_lock:
            observed = (cluster_id, index_id)
            if self._pin is None:
                self._pin = observed
            elif self._pin != observed:
                raise RuntimeError('OpenSearch authority index or cluster changed; restart only after operator verification')

    def initialize(self):
        """Explicit create or verify; never adapt a legacy vector-only index."""
        result = self.backend._request('GET', '', allow_not_found=True)
        error = result.get('error', {}) if isinstance(result, dict) else {}
        if isinstance(result, dict) and result.get('status') == 404 and (
                error.get('type') == 'index_not_found_exception' if isinstance(error, dict) else False):
            reply = self.backend._request('PUT', '', {'settings': {'index': {'knn': True, 'knn.derived_source.enabled': False}},
                                                       'mappings': self._mapping()}, allow_already_exists=True)
            reply_error = reply.get('error', {}) if isinstance(reply, dict) else {}
            concurrent = isinstance(reply_error, dict) and reply_error.get('type') == 'resource_already_exists_exception'
            if not concurrent and (not isinstance(reply, dict) or reply.get('acknowledged') is not True):
                raise RuntimeError('OpenSearch did not acknowledge authority index creation')
            self.verify()
        else:
            _, legacy = self._check_mapping(result, allow_legacy=True)
            if legacy:
                reply = self.backend._request('PUT', '/_mapping',
                                              {'properties': {'history': self._mapping()['properties']['history']}})
                if not isinstance(reply, dict) or reply.get('acknowledged') is not True:
                    raise RuntimeError('OpenSearch did not acknowledge authority history mapping upgrade')
            self.verify()

    def _vector(self, text):
        return list(batch_vectors(self.embedder.embed([text]), 1, self.model, self.backend.dimension)[0])

    def _active(self, content, source, category, revision, creation_digest, history=None):
        _string(content, 'content', _MAX_TEXT)
        _string(source, 'source', 256)
        if category not in _CATEGORIES:
            raise ValueError('unsupported authoritative memory category')
        return {**self.scope, 'state': 'active', 'revision': revision, 'updated_at': _now(),
                'creation_digest': creation_digest, 'content': content, 'source': source,
                'category': category, 'history': list(history or []),
                'entity_keys': [e.casefold() for e in extract_entities(content)],
                'model': self.model, 'vector': self._vector(content)}

    def _read(self, ident):
        if not isinstance(ident, str) or not _ID.fullmatch(ident):
            raise ValueError('invalid memory id')
        result = self.backend._request('GET', '/_doc/' + ident, allow_not_found=True)
        if isinstance(result, dict) and result.get('found') is False and result.get('_id') == ident and result.get('_index') == self.backend.index:
            return None
        if not self._current(result, ident, active_only=False):
            raise RuntimeError('invalid OpenSearch authority readback')
        return result

    def _current(self, doc, ident, *, active_only=True):
        if not isinstance(doc, dict) or doc.get('_index') != self.backend.index or doc.get('_id') != ident or doc.get('found') is not True:
            return False
        row = doc.get('_source')
        if (not isinstance(row, dict) or any(row.get(k) != v for k, v in self.scope.items())
                or type(row.get('revision')) is not int or row['revision'] < 1
                or type(doc.get('_seq_no')) is not int or doc['_seq_no'] < 0
                or type(doc.get('_primary_term')) is not int or doc['_primary_term'] < 1):
            return False
        if row.get('state') == 'forgotten':
            return not active_only
        if not (row.get('state') == 'active' and row.get('model') == self.model
                and isinstance(row.get('content'), str) and 0 < len(row['content']) <= _MAX_TEXT
                and row.get('category') in _CATEGORIES and isinstance(row.get('entity_keys'), list)
                and len(row['entity_keys']) <= 16 and all(isinstance(e, str) for e in row['entity_keys'])
                and isinstance(row.get('source'), str) and 0 < len(row['source']) <= 256
                and isinstance(row.get('updated_at'), str) and 0 < len(row['updated_at']) <= 64
                and isinstance(row.get('creation_digest'), str) and _ID.fullmatch(row['creation_digest'])):
            return False
        history = row.get('history', [])
        if (not isinstance(history, list) or len(history) > row['revision'] - 1
                or any(not isinstance(item, dict)
                       or set(item) != {'revision', 'updated_at', 'content', 'source', 'category'}
                       or type(item.get('revision')) is not int or item['revision'] < 1
                       or item['revision'] >= row['revision']
                       or not isinstance(item.get('updated_at'), str) or not 0 < len(item['updated_at']) <= 64
                       or not isinstance(item.get('content'), str) or not 0 < len(item['content']) <= _MAX_TEXT
                       or not isinstance(item.get('source'), str) or not 0 < len(item['source']) <= 256
                       or item.get('category') not in _CATEGORIES for item in history)):
            return False
        try:
            unit_vector(row.get('vector'), self.backend.dimension)
        except ValueError:
            return False
        return True

    @staticmethod
    def _public(ident, row):
        return {'id': ident, **{key: row[key] for key in ('namespace', 'workspace', 'revision', 'updated_at', 'content', 'source', 'category')},
                'entities': row['entity_keys'], 'status': 'active'}

    def _write(self, ident, row, previous=None):
        self.verify()
        if previous is None:
            path = f'/_create/{ident}?refresh=wait_for&wait_for_active_shards=all'
            expected = 'created'
        else:
            path = (f'/_doc/{ident}?refresh=wait_for&wait_for_active_shards=all&if_seq_no={previous["_seq_no"]}'
                    f'&if_primary_term={previous["_primary_term"]}')
            expected = 'updated'
        response = self.backend._request('PUT', path, row, allow_conflict=True)
        self.backend._lifecycle_ack(response, ident, (expected,))
        self.verify()
        persisted = self._read(ident)
        if persisted is None or any(persisted[k] != response[k] for k in ('_seq_no', '_primary_term')) or persisted['_source'] != row:
            raise RuntimeError('OpenSearch write could not be confirmed by readback; inspect before retrying')

    def remember(self, content, source, category='general', request_id=None):
        _string(content, 'content', _MAX_TEXT)
        _string(source, 'source', 256)
        _string(category, 'category', 32)
        self.verify()
        digest = _digest(content, source, category)
        if request_id is None:
            ident = uuid.uuid4().hex
        else:
            ident = _digest(self.namespace, self.workspace, _string(request_id, 'request id', 256))
            current = self._read(ident)
            if current is not None:
                return self._replay(ident, digest, current)
        row = self._active(content, source, category, 1, digest)
        try:
            self._write(ident, row)
        except WriteConflict:
            if request_id is None:
                raise
            return self._replay(ident, digest, self._read(ident))
        return self._public(ident, row)

    def _replay(self, ident, digest, current):
        if (not self._current(current, ident) or current['_source'].get('creation_digest') != digest
                or current['_source']['revision'] != 1):
            raise ValueError('request id is already bound; inspect the original record')
        return self._public(ident, current['_source'])

    def _at_revision(self, ident, expected_revision):
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError('expected_revision must be a positive integer')
        self.verify()
        current = self._read(ident)
        if not self._current(current, ident):
            raise ValueError('memory not available')
        if current['_source']['revision'] != expected_revision:
            raise WriteConflict('memory revision changed; inspect before retrying')
        return current

    def correct(self, ident, content, source, expected_revision):
        current = self._at_revision(ident, expected_revision)
        old = current['_source']
        history = [*old.get('history', []), {
            'revision': old['revision'], 'updated_at': old['updated_at'], 'content': old['content'],
            'source': old['source'], 'category': old['category'],
        }]
        if len(json.dumps(history, ensure_ascii=False).encode('utf-8')) > _MAX_HISTORY_BYTES:
            raise ValueError('memory history capacity exceeded')
        row = self._active(content, source, old['category'], expected_revision + 1,
                           old['creation_digest'], history)
        self._write(ident, row, current)
        return self._public(ident, row)

    def forget(self, ident, expected_revision):
        current = self._at_revision(ident, expected_revision)
        row = {**self.scope, 'state': 'forgotten', 'revision': expected_revision + 1, 'updated_at': _now()}
        self._write(ident, row, current)
        return {'id': ident, 'status': 'deleted', 'revision': row['revision']}

    def inspect(self, ident):
        self.verify()
        current = self._read(ident)
        self.verify()
        if not self._current(current, ident):
            raise ValueError('memory not available')
        row = self._public(ident, current['_source'])
        row['history'] = list(current['_source'].get('history', []))
        return row

    def browse(self, limit=20, offset=0):
        """Bounded, newest-first active library, with authoritative readback."""
        if type(limit) is not int or not 1 <= limit <= 25 or type(offset) is not int or not 0 <= offset <= 1000:
            raise ValueError('invalid browse window')
        self.verify()
        filters = [{'term': {key: value}} for key, value in {**self.scope, 'state': 'active', 'model': self.model}.items()]
        ranks = self._hits({'bool': {'filter': filters}}, limit + 1, offset=offset,
                           sort=[{'updated_at': 'desc'}, {'_doc': 'asc'}])
        ids = list(ranks)[:limit]
        rows = []
        if ids:
            response = self.backend._request('POST', '/_mget?realtime=true&_source_excludes=history', {'ids': ids})
            docs = response.get('docs') if isinstance(response, dict) else None
            if not isinstance(docs, list) or [d.get('_id') for d in docs] != ids or any('error' in d for d in docs):
                raise RuntimeError('OpenSearch library readback was incomplete')
            for ident, doc in zip(ids, docs, strict=True):
                if self._current(doc, ident) and ranks[ident][1:] == (doc['_seq_no'], doc['_primary_term']):
                    rows.append(self._public(ident, doc['_source']))
        self.verify()
        return {'results': rows, 'next_offset': offset + limit if len(ranks) > limit and offset + limit <= 1000 else None}

    def _hits(self, query, size, *, offset=0, sort=None):
        body = {'size': size, '_source': False, 'seq_no_primary_term': True, 'query': query}
        if sort is not None:
            body.update({'from': offset, 'sort': sort})
        response = self.backend._request('POST', '/_search?allow_partial_search_results=false',
                                         body)
        if not isinstance(response, dict) or response.get('timed_out') is not False or response.get('_shards', {}).get('failed') != 0:
            raise RuntimeError('OpenSearch recall was incomplete')
        hits = response.get('hits', {}).get('hits')
        if not isinstance(hits, list) or len(hits) > size:
            raise RuntimeError('invalid OpenSearch recall candidates')
        ranks = {}
        for position, hit in enumerate(hits, 1):
            ident = hit.get('_id')
            if (hit.get('_index') != self.backend.index or not isinstance(ident, str) or not _ID.fullmatch(ident)
                    or type(hit.get('_seq_no')) is not int or type(hit.get('_primary_term')) is not int):
                raise RuntimeError('invalid OpenSearch recall candidate identity')
            ranks[ident] = (position, hit['_seq_no'], hit['_primary_term'])
        return ranks

    def search(self, query, limit=5):
        _string(query, 'query', _MAX_QUERY_SIZE)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('limit must be 1 through 20')
        chunks = _query_chunks(query)
        if len(chunks) == 1:
            return [row for row, _ in self._search_chunk(chunks[0], limit)[:limit]]

        # Combine the strongest evidence per revision, without rewarding repeat
        # mentions. Re-read after the fan-out so an early hit cannot resurrect a
        # revision corrected or forgotten while a later chunk was searched.
        best = {}
        for chunk in chunks:
            for row, version in self._search_chunk(chunk, limit):
                key = (row['id'], version)
                if key not in best or row['score'] > best[key]['score']:
                    best[key] = row
        ids = list(dict.fromkeys(ident for ident, _ in best))
        rows = []
        for ident, doc in zip(ids, self._recall_docs(ids), strict=True):
            if self._current(doc, ident):
                row = best.get((ident, (doc['_seq_no'], doc['_primary_term'])))
                if row is not None:
                    rows.append(row)
        self.verify()
        return sorted(rows, key=lambda row: (-row['score'], row['id']))[:limit]

    def _recall_docs(self, ids):
        if not ids:
            return []
        response = self.backend._request('POST', '/_mget?realtime=true&_source_excludes=history', {'ids': ids})
        docs = response.get('docs') if isinstance(response, dict) else None
        if (not isinstance(docs, list) or any(not isinstance(d, dict) or 'error' in d for d in docs)
                or [d.get('_id') for d in docs] != ids):
            raise RuntimeError('OpenSearch recall readback was incomplete')
        return docs

    def _search_chunk(self, query, limit):
        self.verify()
        vector = self._vector(query)
        entities = {e.casefold() for e in extract_entities(query)}
        filters = [{'term': {key: value}} for key, value in {**self.scope, 'state': 'active', 'model': self.model}.items()]
        size = min(24, limit * 3)
        lexical = self._hits({'bool': {'filter': filters, 'must': [{'match': {'content': {
            'query': query, 'minimum_should_match': '2<65%'}}}]}}, size)
        semantic = self._hits({'knn': {'vector': {'vector': vector, 'k': size, 'filter': {'bool': {'filter': filters}}}}}, size)
        entity = self._hits({'bool': {'filter': filters, 'must': [{'terms': {'entity_keys': sorted(entities)}}]}}, size) if entities else {}
        ids = list(dict.fromkeys([*lexical, *semantic, *entity]))
        if not ids:
            self.verify()
            return []
        rows = []
        versions = {}
        for ident, doc in zip(ids, self._recall_docs(ids), strict=True):
            if not self._current(doc, ident):
                continue
            version = (doc['_seq_no'], doc['_primary_term'])
            ranks = [table[ident][0] if ident in table and table[ident][1:] == version else None
                     for table in (lexical, semantic, entity)]
            if all(r is None for r in ranks):
                continue
            row = doc['_source']
            stored_vector = unit_vector(row.get('vector'), self.backend.dimension)
            cosine = sum(q * v for q, v in zip(vector, stored_vector, strict=True))
            matches = len(entities.intersection(row['entity_keys']))
            if ranks[0] is None and not matches and (ranks[1] is None or cosine < _MIN_COSINE):
                continue
            versions[ident] = version
            rows.append(dict(self._public(ident, row), embedding_score=round(cosine, 8),
                             entity_score=matches / max(1, len(entities)), lexical_rank=ranks[0], semantic_rank=ranks[1]))
        fused = score_candidates(query, rows)
        if any(r['native_hms_status'] != 'scored' for r in fused):
            # Preserve BSC coverage without silently dropping the channel on a large union.
            fused = [score_candidates(query, [r])[0] for r in rows]
        if any(r['native_hms_status'] != 'scored' for r in fused):
            raise RuntimeError('BSC scoring unavailable')
        for row in fused:
            lex = 1 / (row['lexical_rank'] or 1000) if row['lexical_rank'] else 0.
            row['score'] = round(.30 * lex + .40 * max(0., row['embedding_score'])
                                 + .20 * max(0., row['bsc_similarity']) + .10 * row['entity_score'], 8)
            row['retrieval_method'] = 'opensearch-lexical+vector+bsc+entity-v1'
        self.verify()
        return [(row, versions[row['id']]) for row in sorted(fused, key=lambda row: (-row['score'], row['id']))]
