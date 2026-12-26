"""Native real-protocol vector backends for Elasticsearch and OpenSearch.

The generic gateway adapters in :mod:`palimpsest.vector_adapters` remain the
explicit legacy compatibility mode: they speak a private JSON gateway contract
behind an operator-provided authenticated gateway, and are unchanged. This
module adds bounded native clients that speak the vendors' real REST protocols:

* Elasticsearch 8.x: ``dense_vector`` mappings, document CRUD, and the
  top-level ``knn`` search request.
* OpenSearch 2.x: ``knn_vector`` mappings, document CRUD, and the
  ``query.knn`` search request.

Safety boundaries are shared with the gateway adapters: loopback-only
endpoints unless ``allow_remote`` is explicit, no ambient proxies, redirects
refused, bearer keys never logged or embedded in URLs, bounded timeouts, and
malformed responses rejected. Authentication fails closed: an explicitly
selected ``bearer`` or ``api_key`` mode without a key refuses at construction
instead of issuing unauthenticated requests. An omitted mode is inferred from
the supplied credentials: bearer when a key is present, otherwise none. The
constructor performs configuration
validation only; :meth:`initialize` must be called explicitly and creates a
missing index, never modifying, recreating, or deleting an existing one.

These clients are derived indexes only: SQLite remains the authoritative memory store; remote vectors are derived. A document deletion acknowledgement is
not deletion proof; it says nothing about backups, snapshots, or prior
exports. What is verified here is the protocol contract against loopback
fixtures, not any live vendor deployment.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import ssl
from http.client import HTTPException
from typing import Any, NamedTuple
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from .vector_adapters import _endpoint, _NoRedirect, urlopen
from .vector_identity import unit_vector, validate_record
from .vector_store import VectorMatch

# One extra byte detects oversize without allocating an unbounded body.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_REQUEST_BYTES = 8 * 1024 * 1024

_INDEX_BANNED = set('\\/:*?"|<>,')


def _index_name(index):
    """Elasticsearch/OpenSearch index naming rules, enforced before any request."""
    if (not isinstance(index, str) or not index or len(index) > 255
            or index.startswith(('-', '_', '+')) or index in ('.', '..')
            or not index.isascii() or any(ord(c) < 32 or ord(c) == 127
            or c.isspace() or c in _INDEX_BANNED or c.isupper() for c in index)):
        raise ValueError('invalid search index name')
    return index


def _field_name(field):
    if (not isinstance(field, str) or not field or field == 'metadata' or len(field) > 256
            or any(c not in 'abcdefghijklmnopqrstuvwxyz'
                   'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in field)):
        raise ValueError('invalid vector field name')
    return field


def _document_id(key):
    """Restrict document keys to a transport-safe subset, then percent-encode."""
    if (not isinstance(key, str) or not key or len(key) > 512
            or key in ('.', '..')
            or any(ord(c) < 32 or ord(c) == 127 for c in key)
            or any(c in '/\\?#&=%' or c.isspace() for c in key)):
        raise ValueError('invalid document key')
    return quote(key, safe='')


def _authorization(auth_mode, api_key, username, password):
    if auth_mode not in {'none', 'bearer', 'api_key', 'basic'}:
        raise ValueError('invalid native vector authentication mode')
    if auth_mode == 'basic':
        if api_key is not None or not isinstance(username, str) or not username or ':' in username or not isinstance(password, str) or not password:
            raise ValueError('invalid native vector basic credentials')
        if any(ord(c) < 32 or ord(c) == 127 for c in username + password):
            raise ValueError('invalid native vector basic credentials')
        return 'Basic ' + base64.b64encode((username + ':' + password).encode('utf-8')).decode('ascii')
    if username is not None or password is not None:
        raise ValueError('conflicting native vector credentials')
    if api_key is not None:
        if (not isinstance(api_key, str) or not api_key or len(api_key) > 8192
                or any(not 33 <= ord(c) <= 126 for c in api_key)):
            raise ValueError('invalid vector API key')
    if auth_mode == 'none':
        if api_key is not None: raise ValueError('conflicting native vector credentials')
        return None
    if api_key is None:
        # An explicitly declared credentialed mode must never degrade to
        # sending an unauthenticated request.
        if auth_mode == 'api_key':
            raise ValueError('native vector API key required')
        raise ValueError('native vector bearer token required')
    return ('ApiKey ' if auth_mode == 'api_key' else 'Bearer ') + api_key


def _canonical_field_mapping(mapping):
    """OpenSearch serializes default empty method parameters explicitly."""
    if isinstance(mapping, dict) and isinstance(mapping.get('method'), dict):
        method=dict(mapping['method'])
        if method.get('parameters') == {}:
            method.pop('parameters')
        return dict(mapping, method=method)
    return mapping


class _JSONResponse(NamedTuple):
    status: int | None
    body: Any


def _unique_json_object(pairs):
    body = dict(pairs)
    if len(body) != len(pairs):
        raise ValueError('duplicate vector response field')
    return body


def _decode_response(raw, *, with_status):
    try:
        # Status-aware callers use exact body evidence; do not collapse
        # contradictory fields before they can validate that evidence.
        return json.loads(raw, object_pairs_hook=_unique_json_object if with_status else None)
    except ValueError:
        raise ValueError('malformed vector response') from None


class WriteConflict(RuntimeError):
    """OpenSearch refused an atomic create or compare-and-swap."""


class _NativeSearchVectorStore:
    """Real-protocol REST client bound to one configured index and dimension.

    The constructor validates configuration only and performs no network
    access. Every operation is a bounded request; the vector dimension is
    pinned at construction and enforced on every vector, and the vector
    metadata is validated with the shared :mod:`palimpsest.vector_identity`
    helpers (including complete versioned identity for versioned records).

    Authentication modes are explicit. ``bearer`` and ``api_key`` refuse at
    construction when no key is supplied; ``none`` refuses a key. Omitting
    ``auth_mode`` infers bearer from a supplied key and none otherwise, so a
    declared credentialed mode never degrades to an unauthenticated request.
    """

    backend = None
    vector_type = None
    dims_key = None

    def __init__(self, base_url, index, dimension, *, api_key=None, timeout=10.0,
                 allow_remote=False, vector_field='vector', auth_mode=None,
                 username=None, password=None, ca_file=None):
        self.base_url = _endpoint(base_url, allow_remote)
        self.index = _index_name(index)
        self._verified_response_binding = None
        if type(dimension) is not int or dimension < 1:
            raise ValueError('dimension must be a positive integer')
        self.dimension = dimension
        if (api_key is not None and (not isinstance(api_key, str)
                                     or '\r' in api_key or '\n' in api_key)):
            raise ValueError('invalid vector API key')
        self.api_key = api_key
        # An omitted mode is inferred from the supplied credentials so the
        # historical key-only default stays bearer, while a keyless loopback
        # client stays unauthenticated. An explicit mode is never inferred.
        if auth_mode is None:
            auth_mode = 'bearer' if api_key is not None else 'none'
        self._authorization = _authorization(auth_mode, api_key, username, password)
        if not math.isfinite(float(timeout)) or not 0 < float(timeout) <= 300:
            raise ValueError('timeout must be finite and in (0, 300] seconds')
        self.timeout = float(timeout)
        self.vector_field = _field_name(vector_field)
        self._lifecycle_pin = None
        self._tls_opener = None
        self._ca_file = ca_file
        if ca_file is not None:
            context = ssl.create_default_context(cafile=ca_file)
            self._tls_opener = build_opener(ProxyHandler({}), _NoRedirect(),
                                           HTTPSHandler(context=context)).open

    def _request(self, method, path, body=None, *, allow_not_found=False, root=False,
                 allow_conflict=False, allow_already_exists=False, with_status=False):
        """One bounded JSON request; optionally return transport status with the body."""
        data = None if body is None else json.dumps(body).encode()
        if data is not None and len(data) > MAX_REQUEST_BYTES:
            raise ValueError('vector request exceeded byte limit')
        headers = {'Content-Type': 'application/json'}
        if self._authorization:
            headers['Authorization'] = self._authorization
        request = Request(f'{self.base_url}{path}' if root else f'{self.base_url}/{self.index}{path}', data=data,
                          headers=headers, method=method)
        try:
            with (self._tls_opener or urlopen)(request, timeout=self.timeout) as response:
                status = response.status if with_status else None
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            status = exc.code
            if allow_conflict and status == 409:
                exc.close()
                raise WriteConflict('OpenSearch write conflict; reread before retrying') from None
            raw = b''
            if (allow_not_found and status == 404) or (allow_already_exists and status == 400):
                try:
                    raw = exc.read(MAX_RESPONSE_BYTES + 1)
                except (OSError, ValueError, HTTPException):
                    raw = b''
            exc.close()
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError('vector response exceeded byte limit') from None
            if raw:
                payload = _decode_response(raw, with_status=with_status)
                error = payload.get('error') if isinstance(payload, dict) else None
                if status == 404 or (isinstance(error, dict)
                                     and error.get('type') == 'resource_already_exists_exception'):
                    return _JSONResponse(status, payload) if with_status else payload
            raise RuntimeError(f'{self.backend} vector request failed') from None
        except (OSError, ValueError, HTTPException):
            raise RuntimeError(f'{self.backend} vector request failed') from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError('vector response exceeded byte limit')
        payload = _decode_response(raw, with_status=with_status) if raw else None
        return _JSONResponse(status, payload) if with_status else payload

    @property
    def _response_index(self):
        # Document and attribution clients copy a backend and select another index.
        # An authority's verified alias is valid only for the original request target.
        binding = self._verified_response_binding
        return binding[1] if binding and binding[0] == self.index else self.index

    def _accept_verified_concrete_index(self, index):
        """Bind alias response validation to the concrete index pinned by authority.verify()."""
        self._verified_response_binding = (self.index, _index_name(index))

    def inspect(self):
        """Read-only readiness check; never initializes or changes an index."""
        result = {'backend': self.backend, 'dimension': self.dimension,
                  'ready': False, 'reason': 'backend_unavailable',
                  'retention_proof': False, 'authoritative': False}
        try:
            document = self._request('GET', '', allow_not_found=True)
            if isinstance(document, dict) and 'error' in document:
                error = document['error']
                kind = error.get('type') if isinstance(error, dict) else error
                if kind == 'index_not_found_exception':
                    result['reason'] = 'index_missing'
                return result
            mapping = document[self.index]['mappings']['properties'][self.vector_field]
            mapping = _canonical_field_mapping(mapping)
            expected = self._field_mapping()
            if not isinstance(mapping, dict) or any(mapping.get(k) != v for k, v in expected.items()):
                result['reason'] = 'mapping_mismatch'
                return result
            if self.backend == 'opensearch' and document[self.index].get('settings', {}).get('index', {}).get('knn') not in (True, 'true'):
                result['reason'] = 'knn_disabled'
                return result
            result.update(ready=True, reason='ready')
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            pass
        return result

    def initialize(self):
        """Explicitly create a missing index or verify its cosine mapping."""
        document = self._request('GET', '', allow_not_found=True)
        if isinstance(document, dict) and 'error' in document:
            error = document['error']
            kind = error.get('type') if isinstance(error, dict) else error
            if kind != 'index_not_found_exception':
                raise RuntimeError('search index inspection failed')
            body = {'mappings': {'properties': {
                self.vector_field: self._field_mapping(),
                'metadata': {'type': 'object', 'enabled': False}}}}
            if self.backend == 'opensearch':
                body['settings'] = {'index': {'knn': True}, 'index.knn.derived_source.enabled': False}
            acknowledgement = self._request('PUT', '', body)
            if not isinstance(acknowledgement, dict) or acknowledgement.get('acknowledged') is not True:
                raise ValueError('malformed index acknowledgement')
            document = self._request('GET', '')
        try:
            mapping = document[self.index]['mappings']['properties'][self.vector_field]
            mapping = _canonical_field_mapping(mapping)
            expected = self._field_mapping()
            if self.backend == 'opensearch' and document[self.index].get('settings', {}).get('index', {}).get('knn') not in (True, 'true'):
                raise ValueError('OpenSearch kNN setting must be enabled')
            if any(mapping.get(key) != value for key, value in expected.items()):
                raise ValueError('incompatible vector index mapping')
        except (TypeError, KeyError):
            raise ValueError('incompatible vector index mapping') from None

    def _validated(self, vector, metadata):
        meta = {} if metadata is None else metadata
        if not isinstance(meta, dict):
            raise ValueError('vector metadata must be an object')
        if 'dimension' in meta and (type(meta['dimension']) is not int
                                    or meta['dimension'] != self.dimension):
            raise ValueError('vector dimension mismatch')
        return validate_record(vector, {**meta, 'dimension': self.dimension})

    def upsert(self, key, vector, metadata=None):
        """Store one document with the real index document PUT protocol."""
        document_id = _document_id(key)
        values = self._validated(vector, metadata)
        document = self._request('PUT', f'/_doc/{document_id}',
                                 {self.vector_field: list(values),
                                  'metadata': {} if metadata is None else metadata})
        if (not isinstance(document, dict)
                or document.get('_id') != key or document.get('_index') != self._response_index
                or document.get('result') not in ('created', 'updated')):
            raise ValueError('malformed vector acknowledgement')

    def get(self, key):
        """Read back one stored document source, or None when it is absent."""
        document_id = _document_id(key)
        document = self._request('GET', f'/_doc/{document_id}', allow_not_found=True)
        if isinstance(document, dict):
            if 'error' in document:
                raise RuntimeError(f'{self.backend} vector request failed')
            if document.get('_id') != key or document.get('_index') != self._response_index:
                raise ValueError('vector document binding mismatch')
            if document.get('found') is True:
                if isinstance(document.get('_source'), dict):
                    source = document['_source']
                    metadata = source.get('metadata', {})
                    values = self._validated(source.get(self.vector_field), metadata)
                    return list(values), metadata
                raise ValueError('malformed vector response')
            if document.get('found') is False:
                return None
        raise ValueError('malformed vector response')

    def delete(self, key):
        """Delete one document through the real document DELETE protocol.

        The acknowledgement is not deletion proof: it says the backend no
        longer serves the document, nothing about backups, snapshots, or prior
        exports. Absent documents are not an error, matching SQLite semantics.
        """
        document_id = _document_id(key)
        document = self._request('DELETE', f'/_doc/{document_id}', allow_not_found=True)
        if isinstance(document, dict):
            if 'error' in document:
                raise RuntimeError(f'{self.backend} vector request failed')
            if document.get('_id') != key or document.get('_index') != self._response_index:
                raise ValueError('vector document binding mismatch')
            if document.get('result') in ('deleted', 'not_found'):
                return
        raise ValueError('malformed vector acknowledgement')

    def search(self, vector, limit=10):
        """kNN search bounded by the protocol (k and num_candidates <= 10000)."""
        values = unit_vector(vector, self.dimension)
        if type(limit) is not int:
            raise ValueError('limit must be an integer')
        if limit < 1:
            return []
        if limit > 10000:
            raise ValueError('limit must be at most 10000')
        document = self._request('POST', '/_search', self._search_body(values, limit))
        if (not isinstance(document, dict) or not isinstance(document.get('hits'), dict)
                or not isinstance(document['hits'].get('hits'), list)):
            raise ValueError('malformed vector response')
        if document.get('timed_out', False) is not False:
            raise ValueError('partial vector search response')
        shards = document.get('_shards', {})
        if not isinstance(shards, dict) or type(shards.get('failed', 0)) is not int or shards.get('failed', 0) != 0:
            raise ValueError('partial vector search response')
        matches = []
        seen = set()
        try:
            for row in document['hits']['hits']:
                if not isinstance(row, dict):
                    raise ValueError('malformed vector match')
                key, score, source = row['_id'], row['_score'], row['_source']
                if (not isinstance(key, str) or not key or key in seen
                        or type(score) not in (int, float) or not math.isfinite(score)
                        or not 0.0 <= score <= 1.0
                        or not isinstance(source, dict)):
                    raise ValueError('malformed vector match')
                if row.get('_index') != self._response_index:
                    raise ValueError('vector search index mismatch')
                metadata = source.get('metadata', {})
                self._validated(source.get(self.vector_field), metadata)
                if (not isinstance(metadata, dict)
                        or ('dimension' in metadata
                            and (type(metadata['dimension']) is not int
                                 or metadata['dimension'] != self.dimension))):
                    raise ValueError('malformed vector match')
                seen.add(key)
                matches.append(VectorMatch(key, 2.0 * float(score) - 1.0, metadata))
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise ValueError('malformed vector match') from None
        if len(matches) > limit:
            raise ValueError('vector response exceeded limit')
        return matches

    def _search_body(self, values, limit):
        raise NotImplementedError

    def close(self):
        """No persistent connections are owned by the native client."""


class NativeElasticsearchVectorStore(_NativeSearchVectorStore):
    """Elasticsearch 8.x dense_vector client for one index and dimension."""

    backend = 'elasticsearch'
    vector_type = 'dense_vector'
    dims_key = 'dims'

    def _field_mapping(self):
        return {'type': 'dense_vector', 'dims': self.dimension,
                'index': True, 'similarity': 'cosine'}

    def _search_body(self, values, limit):
        return {'size': limit, 'knn': {'field': self.vector_field,
                                       'query_vector': list(values), 'k': limit,
                                       'num_candidates': min(10000, limit * 10)}}


class NativeOpenSearchVectorStore(_NativeSearchVectorStore):
    """OpenSearch 2.x knn_vector client for one index and dimension."""

    backend = 'opensearch'
    vector_type = 'knn_vector'
    dims_key = 'dimension'
    # The native client returns a complete durable create/update
    # acknowledgement (index, id, result, shard counts, _seq_no/_primary_term)
    # and supports exact readback, which the aggregate's authority-observed
    # deadline boundary requires.  Deadline enforcement itself is an authority
    # observation over that durable acknowledgement, not a storage predicate.
    supports_authority_ack_commit_guard = True

    def _lifecycle_identity(self):
        """Pin cluster, concrete index instance and configured namespace.

        No index creation, aliases, routing, proxies or insecure remote HTTP.
        UUID observations fence replacement before/after each operation; the
        REST API cannot atomically condition a document write on an index UUID.
        """
        try:
            parsed = urlparse(self.base_url)
            if parsed.path not in ('', '/'):
                return None
            from ipaddress import ip_address
            try:
                local = ip_address(parsed.hostname).is_loopback
            except ValueError:
                local = parsed.hostname == 'localhost'
            if not local and parsed.scheme != 'https':
                return None
            cluster = self._request('GET', '/', root=True)
            if cluster['version']['distribution'] != 'opensearch':
                return None
            if str(cluster['version']['number']).split('.')[0] not in ('2', '3'):
                return None
            cluster_uuid = cluster['cluster_uuid']
            document = self._request('GET', '')
            if set(document) != {self._response_index}:
                return None
            info = document[self._response_index]
            settings = info['settings']['index']
            index_uuid = settings['uuid']
            configured_aliases = info.get('aliases', {})
            if self.index == self._response_index:
                if configured_aliases != {}:
                    return None
            else:
                alias_config = configured_aliases.get(self.index) if isinstance(configured_aliases, dict) else None
                alias_state = self._request('GET', '/_alias/' + self.index, root=True)
                if (set(configured_aliases) != {self.index} or not isinstance(alias_config, dict)
                        or alias_config.get('is_write_index') is not True
                        or not isinstance(alias_state, dict) or set(alias_state) != {self._response_index}):
                    return None
            if settings.get('knn') not in (True, 'true'):
                return None
            if info['mappings'].get('_routing', {}).get('required', False):
                return None
            if _canonical_field_mapping(info['mappings']['properties'][self.vector_field]) != self._field_mapping():
                return None
            for value in (cluster_uuid, index_uuid):
                if (not isinstance(value, str) or not value or value == '_na_'
                        or len(value) > 128 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in value)):
                    return None
            binding = (self.base_url, self.index, self._response_index, self.vector_field,
                       self.dimension, cluster_uuid, index_uuid)
            if self._lifecycle_pin is None:
                self._lifecycle_pin = binding
            if self._lifecycle_pin != binding:
                return None
            return 'opensearch-instance-v1:' + hashlib.sha256(
                json.dumps(binding, separators=(',', ':')).encode()).hexdigest()
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            return None

    def _lifecycle_check(self, target_id):
        if not target_id or self._lifecycle_identity() != target_id:
            raise RuntimeError('vector_backend_identity_mismatch')

    def _lifecycle_ack(self, document, key, results):
        expected_index = getattr(self, '_response_index', self.index)
        if (not isinstance(document, dict) or document.get('_index') != expected_index
                or document.get('_id') != key or document.get('result') not in results):
            raise ValueError('malformed lifecycle acknowledgement')
        shards = document.get('_shards', {})
        if (not isinstance(shards, dict) or type(shards.get('total')) is not int
                or shards['total'] < 1 or type(shards.get('successful')) is not int
                or shards['successful'] != shards['total']
                or type(shards.get('failed')) is not int or shards['failed'] != 0
                or type(document.get('_seq_no')) is not int or document['_seq_no'] < 0
                or type(document.get('_primary_term')) is not int or document['_primary_term'] < 1):
            raise ValueError('incomplete lifecycle acknowledgement')

    def _lifecycle_upsert(self, key, vector, metadata, target_id):
        values = self._validated(vector, metadata)
        self._lifecycle_check(target_id)
        document = self._request('PUT', f'/_doc/{_document_id(key)}?wait_for_active_shards=all&refresh=wait_for',
                                 {self.vector_field: list(values), 'metadata': metadata})
        # Never retry an uncertain write. The caller's durable intent remains.
        self._lifecycle_ack(document, key, ('created', 'updated'))
        self._lifecycle_check(target_id)
        # Compare the exact persisted source, not get()'s normalized view:
        # normalizing a unit float vector twice can move it by one ULP.
        record = self._request('GET', f'/_doc/{_document_id(key)}', allow_not_found=True)
        source = record.get('_source') if isinstance(record, dict) else None
        if (not isinstance(source, dict) or record.get('found') is not True
                or record.get('_index') != self.index or record.get('_id') != key
                or source.get('metadata') != metadata
                or source.get(self.vector_field) != list(values)):
            raise ValueError('lifecycle write readback mismatch')
        self._validated(source[self.vector_field], source['metadata'])
        self._lifecycle_check(target_id)

    def _lifecycle_audit_get(self, key):
        """Read one exact document for an observational drift audit.

        Unlike search/get convenience paths, this checks any shard accounting
        returned by the server and preserves an inaccessible target as unknown.
        It performs one GET and never initializes or mutates the index.
        """
        document = self._request(
            'GET', f'/_doc/{_document_id(key)}', allow_not_found=True
        )
        if not isinstance(document, dict) or 'error' in document:
            raise RuntimeError('vector audit read unavailable')
        shards = document.get('_shards')
        if shards is not None:
            if (not isinstance(shards, dict)
                    or type(shards.get('total')) is not int
                    or type(shards.get('successful')) is not int
                    or type(shards.get('failed')) is not int
                    or shards['total'] < 1
                    or shards['successful'] != shards['total']
                    or shards['failed'] != 0):
                raise RuntimeError('vector audit shard outcome unknown')
        if document.get('found') is False:
            return None
        if (document.get('found') is not True or document.get('_index') != self._response_index
                or document.get('_id') != key
                or not isinstance(document.get('_source'), dict)):
            raise RuntimeError('vector audit document binding unknown')
        source = document['_source']
        metadata = source.get('metadata')
        vector = source.get(self.vector_field)
        if not isinstance(metadata, dict):
            raise RuntimeError('vector audit metadata unknown')
        return self._validated(vector, metadata), metadata

    def _lifecycle_delete(self, key, target_id):
        self._lifecycle_check(target_id)
        document = self._request('DELETE', f'/_doc/{_document_id(key)}?wait_for_active_shards=all&refresh=wait_for',
                                 allow_not_found=True)
        self._lifecycle_ack(document, key, ('deleted', 'not_found'))
        self._lifecycle_check(target_id)
        if self.get(key) is not None:
            raise ValueError('lifecycle delete readback mismatch')
        self._lifecycle_check(target_id)
        return True

    def _field_mapping(self):
        return {'type': 'knn_vector', 'dimension': self.dimension,
                'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'cosinesimil'}}

    def _search_body(self, values, limit):
        return {'size': limit, 'query': {'knn': {
            self.vector_field: {'vector': list(values), 'k': limit}}}}


NATIVE_BACKENDS = {
    'elasticsearch': NativeElasticsearchVectorStore,
    'opensearch': NativeOpenSearchVectorStore,
}


def create_native_vector_backend(name, base_url, index, dimension, **kwargs):
    """Explicitly select a native real-protocol backend by name.

    SQLite uses base_url=None, index=None and an explicit absolute local path
    keyword. Selection is inert; initialize() is required before writes.
    The generic gateway adapters in ``palimpsest.vector_adapters`` remain the
    legacy compatibility mode and are never returned by this factory; other
    backend names are refused until a native client is actually implemented.
    """
    if name == "sqlite3":
        from palimpsest.backend_lifecycle import ExplicitSQLiteBackend
        path = kwargs.pop("path", None)
        if base_url is not None or index is not None or kwargs:
            raise ValueError("SQLite accepts PATH and DIMENSION only")
        return ExplicitSQLiteBackend(path, dimension)
    if name == 'weaviate':
        from .weaviate_vector_backend import WeaviateVectorBackend
        # Weaviate's own client tolerates a keyless bearer default (no header
        # is sent without a key); keep that historical default for this branch.
        auth_mode = kwargs.pop('auth_mode', None)
        if auth_mode is None:
            auth_mode = 'bearer'
        if auth_mode not in {'none', 'bearer'} or kwargs.pop('username', None) is not None or kwargs.pop('password', None) is not None:
            raise ValueError('unsupported Weaviate authentication configuration')
        if auth_mode == 'none' and kwargs.get('api_key'):
            raise ValueError('conflicting Weaviate credentials')
        field = kwargs.pop('vector_field', 'vector')
        if field != 'vector': raise ValueError('Weaviate uses unnamed vectors')
        return WeaviateVectorBackend(base_url, class_name=index, dimension=dimension, **kwargs)
    if name == 'mongodb':
        from .mongo_vector_backend import MongoVectorStore
        return MongoVectorStore(dimension, uri=base_url, index=index, **kwargs)
    if not isinstance(name, str) or name not in NATIVE_BACKENDS:
        raise ValueError('unsupported native vector backend')
    return NATIVE_BACKENDS[name](base_url, index, dimension, **kwargs)
_NATIVE_SELECTOR_PREFIX = 'PALIMPSEST_NATIVE_VECTOR_'


def native_vector_backend_from_environment(environ=None):
    """Select a native vector backend from explicit environment configuration.

    ``PALIMPSEST_NATIVE_VECTOR_BACKEND`` is the opt-in selector. When it is
    absent, ``None`` is returned and callers keep their default vector store.
    When it is present, the configuration must be complete and valid: an
    unsupported backend name, or a missing or invalid ``_URL``, ``_INDEX``,
    ``_DIMENSION``, ``_API_KEY``, ``_TIMEOUT`` or ``_FIELD`` value raises
    ``ValueError`` instead of being silently ignored or falling back to a
    different backend. Error messages name the offending variable only and
    never include configured values.

    * ``PALIMPSEST_NATIVE_VECTOR_BACKEND``: ``elasticsearch`` or ``opensearch``.
    * ``PALIMPSEST_NATIVE_VECTOR_URL``: endpoint, loopback-only unless
      ``PALIMPSEST_NATIVE_VECTOR_ALLOW_REMOTE`` is explicitly true.
    * ``PALIMPSEST_NATIVE_VECTOR_INDEX``: index name.
    * ``PALIMPSEST_NATIVE_VECTOR_DIMENSION``: pinned vector dimension.
    * ``PALIMPSEST_NATIVE_VECTOR_API_KEY``: optional key. With no explicit
      ``_AUTH_MODE`` the mode is inferred: bearer when this is set, else none.
    * ``PALIMPSEST_NATIVE_VECTOR_AUTH_MODE``: optional explicit ``bearer``,
      ``api_key``, ``basic`` or ``none``. ``bearer`` and ``api_key`` require a
      key and refuse without one; ``none`` refuses a key.
    * ``PALIMPSEST_NATIVE_VECTOR_TIMEOUT``: optional per-request timeout.
    * ``PALIMPSEST_NATIVE_VECTOR_FIELD``: optional document vector field.

    SQLite uses BACKEND=sqlite3, PATH (absolute, operator-verified local), and
    DIMENSION only; no URL/INDEX/credentials. It creates no files or tables at
    selection, and requires explicit initialize() before writes. The factory
    also supports mongodb and weaviate through their native implementations.

    Selection performs configuration validation only: no request is made and
    no index is created or inspected. ``initialize`` must still be called
    explicitly before the backend is used.
    """
    import os
    env = os.environ if environ is None else environ
    name = env.get(_NATIVE_SELECTOR_PREFIX + 'BACKEND')
    if name is None:
        return None
    if name == "sqlite3":
        allowed = {"BACKEND", "PATH", "DIMENSION"}
        if any(key.startswith(_NATIVE_SELECTOR_PREFIX)
               and key[len(_NATIVE_SELECTOR_PREFIX):] not in allowed for key in env):
            raise ValueError("SQLite accepts PATH and DIMENSION only")
        try:
            dimension = int(env.get(_NATIVE_SELECTOR_PREFIX + "DIMENSION", ""))
        except (ValueError, TypeError):
            raise ValueError("PALIMPSEST_NATIVE_VECTOR_DIMENSION must be an integer") from None
        return create_native_vector_backend(name, None, None, dimension,
            path=env.get(_NATIVE_SELECTOR_PREFIX + "PATH"))
    missing = [f'{_NATIVE_SELECTOR_PREFIX}{key}' for key in ('URL', 'INDEX', 'DIMENSION')
               if not env.get(_NATIVE_SELECTOR_PREFIX + key)]
    if missing:
        raise ValueError('incomplete native vector configuration: ' + ', '.join(missing))
    try:
        dimension = int(env[_NATIVE_SELECTOR_PREFIX + 'DIMENSION'])
    except (TypeError, ValueError):
        raise ValueError('PALIMPSEST_NATIVE_VECTOR_DIMENSION must be an integer') from None
    raw_timeout = env.get(_NATIVE_SELECTOR_PREFIX + 'TIMEOUT')
    try:
        timeout = 10.0 if raw_timeout is None or raw_timeout == '' else float(raw_timeout)
    except (TypeError, ValueError):
        raise ValueError('PALIMPSEST_NATIVE_VECTOR_TIMEOUT must be a number') from None
    raw_remote = env.get(_NATIVE_SELECTOR_PREFIX + 'ALLOW_REMOTE', '').strip().lower()
    if raw_remote not in {'', '0', 'false', 'no', '1', 'true', 'yes'}:
        raise ValueError('PALIMPSEST_NATIVE_VECTOR_ALLOW_REMOTE must be boolean')
    allow_remote = raw_remote in {'1', 'true', 'yes'}
    if name == 'mongodb':
        if env.get(_NATIVE_SELECTOR_PREFIX + 'AUTH_MODE') or env.get(_NATIVE_SELECTOR_PREFIX + 'API_KEY') or env.get(_NATIVE_SELECTOR_PREFIX + 'USERNAME') or env.get(_NATIVE_SELECTOR_PREFIX + 'PASSWORD'):
            raise ValueError('MongoDB credentials must use driver URI configuration')
        return create_native_vector_backend(name, env[_NATIVE_SELECTOR_PREFIX + 'URL'],
            env[_NATIVE_SELECTOR_PREFIX + 'INDEX'], dimension,
            database=env.get(_NATIVE_SELECTOR_PREFIX + 'DATABASE'),
            collection_name=env.get(_NATIVE_SELECTOR_PREFIX + 'COLLECTION'),
            timeout=timeout, allow_remote=allow_remote)
    return create_native_vector_backend(
        name,
        env[_NATIVE_SELECTOR_PREFIX + 'URL'],
        env[_NATIVE_SELECTOR_PREFIX + 'INDEX'],
        dimension,
        api_key=env.get(_NATIVE_SELECTOR_PREFIX + 'API_KEY') or None,
        timeout=timeout,
        allow_remote=allow_remote,
        vector_field=env.get(_NATIVE_SELECTOR_PREFIX + 'FIELD') or 'vector',
        # Omitted AUTH_MODE is inferred by the constructor: bearer when an
        # explicit key is supplied, otherwise none. An explicit mode is
        # validated fail-closed and never degrades.
        auth_mode=env.get(_NATIVE_SELECTOR_PREFIX + 'AUTH_MODE'),
        username=env.get(_NATIVE_SELECTOR_PREFIX + 'USERNAME'),
        password=env.get(_NATIVE_SELECTOR_PREFIX + 'PASSWORD'),
        **({'ca_file': env[_NATIVE_SELECTOR_PREFIX + 'CA_FILE']}
           if env.get(_NATIVE_SELECTOR_PREFIX + 'CA_FILE') else {}),
    )
