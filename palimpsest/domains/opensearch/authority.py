"""OpenSearch-authoritative memory core, with no local database or projection.

Each record is one versioned OpenSearch document. Text, model identity, entity
keys and a normalized vector are committed together. This is deliberately a
bounded core, not an emulation of the larger SQLite Store API.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from itertools import pairwise
from threading import Lock
from urllib.parse import urlsplit

from palimpsest import typo_fallback
from palimpsest.bsc_association import MAX_CANDIDATES as _LITERAL_CANDIDATE_MAX
from palimpsest.embedding_provider import RemoteGPUEmbeddingProvider
from palimpsest.native_hms import score_candidates
from palimpsest.native_search_backends import (
    NativeOpenSearchVectorStore,
    WriteConflict,
    _canonical_field_mapping,
    native_vector_backend_from_environment,
)
from palimpsest.opensearch_relationship import (
    AdmittedCurrentWitness,
    RelationshipRecall,
    recall_relationships,
)
from palimpsest.opensearch_search_envelope import complete_search_execution
from palimpsest.relationship_policy import OPENSEARCH_RELATIONSHIP_CANDIDATE_MAX, validate_policy
from palimpsest.retrieval import (
    LiteralQuerySupport,
    normalize_query_support_input,
    phrase_match,
    project_keywords,
    query_candidate_tokens,
    query_support_decision,
    query_support_tokens,
)
from palimpsest.store import extract_entities
from palimpsest.temporal import aware_timestamp, instant_value, overlap_bounds
from palimpsest.vector_identity import batch_vectors, unit_vector

SCHEMA = 'palimpsest-authority-v1'
PREFIX = 'PALIMPSEST_OPENSEARCH_AUTHORITY_'
_OPERATIONAL_SCHEMA = 'palimpsest-authority-v2'
_HISTORICAL_LEXICAL_SCHEMA = 'palimpsest-authority-v3-historical-lexical'
_CONFLICT_SCHEMA = 'palimpsest-authority-v5-conflict-receipts'
_CONFLICT_FIELDS = ('conflict_status', 'conflict_group', 'conflict_members', 'conflict_events',
                    'conflict_receipts')
_CATEGORIES = frozenset({'general', 'user_pref', 'fact', 'procedure', 'preference'})
_OPERATIONAL_CATEGORIES = _CATEGORIES | {'operational'}
_PREFETCH_CATEGORIES = _CATEGORIES
# SQLite rejects these conflict states at retrieval admission and keeps the
# winner recallable. A record without the field is an ordinary claim.
_CONFLICT_BLOCKED = ('unresolved', 'conflict', 'resolved_alternative')
_ID = re.compile(r'[a-f0-9]{32,64}\Z')
_MAX_TEXT = 4096
# Keep active documents readable inside the transport's response-size limit.
# Recall and browse do not request this unindexed payload.
_MAX_HISTORY_BYTES = 48 * 1024
_QUERY_CHUNK_SIZE = 1024
_MAX_QUERY_SIZE = 4096  # At most five chunks, each non-final cut consuming at least 819 characters.
_MIN_COSINE = 0.70
_RETENTION_VERSION = 'opensearch-retention-v1'
_FORGET_VERSION = 'opensearch-forget-v1'
_FORGET_RECEIPT_FIELDS = frozenset({'contract_version', 'operation', 'scope', 'target',
                                    'expected_revision', 'revision', 'actor', 'digest'})
_FORGET_TOMBSTONE_FIELDS = frozenset({'namespace', 'workspace', 'state', 'revision',
                                      'updated_at', 'retention_request_id', 'retention_receipt'})
_FORGET_CLAIM_STATE = 'forget_claim'
_FORGET_CLAIM_FIELDS = frozenset({'namespace', 'workspace', 'state', 'updated_at',
                                  'retention_request_id', 'retention_receipt'})
_REVISION_RETENTION_VERSION = 'opensearch-revision-retention-v1'
_REVISION_RETENTION_SCHEMA = 'palimpsest-authority-revision-retention-v1'
_RETENTION_BATCH_MAX = 100
_RETENTION_CUTOFF_LOOKAHEAD = 100
_REVISION_POLICIES = frozenset({'suppress', 'delete'})
_REVISION_POLICY_FIELDS = frozenset({'revision', 'expires_at', 'policy', 'status',
                                     'request_id', 'request_digest', 'updated_at',
                                     'content_sha256'})
_REVISION_POLICY_STATES = frozenset({'pending', 'suppressed', 'deleted'})
_HISTORY_FIELDS = frozenset({'revision', 'updated_at', 'content', 'source', 'category'})
_REDACTED_FIELDS = frozenset({'revision', 'updated_at', 'source', 'category',
                              'redacted', 'content_sha256'})


@dataclass(frozen=True)
class _RelationshipWitnessSelector:
    id: str
    revision: int


@dataclass(frozen=True)
class _RelationshipWitnessPacket:
    """Public rows and ordered chain selectors from per-document validation."""

    rows: tuple[dict, ...]
    chains: tuple[tuple[_RelationshipWitnessSelector, ...], ...]
    truncation_reasons: tuple[str, ...]

    @property
    def retrieval_status(self) -> str:
        return 'supported' if self.rows else 'insufficient_evidence'

    @property
    def abstention_reason(self) -> str | None:
        return None if self.rows else 'no_eligible_evidence'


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


def _temporal_value(value, name):
    parsed = aware_timestamp(value, name)
    return parsed.isoformat().replace('+00:00', 'Z')


def _verification_object(value):
    if not isinstance(value, dict):
        raise ValueError('malformed OpenSearch authority verification response')
    return value


class OpenSearchAuthority:
    def __init__(self, backend, embedder, namespace, workspace, *, operational=False, historical_lexical=False,
                 conflict_resolution=False):
        if type(operational) is not bool:
            raise ValueError('operational authority opt-in must be a boolean')
        self._operational = operational
        if type(historical_lexical) is not bool or (historical_lexical and operational):
            raise ValueError('historical lexical authority requires its own index layout')
        self._historical_lexical = historical_lexical
        if type(conflict_resolution) is not bool:
            raise ValueError('conflict resolution authority opt-in must be a boolean')
        # Reviewed conflict state is additive record metadata, so it gets its
        # own generation rather than changing the v1 layout in place.
        if conflict_resolution and (operational or historical_lexical):
            raise ValueError('conflict resolution authority requires its own index layout')
        self._conflict_resolution = conflict_resolution
        self.backend = backend
        self.embedder = embedder
        self.namespace = _string(namespace, 'namespace', 128)
        self.workspace = _string(workspace, 'workspace', 128)
        self.scope = {'namespace': self.namespace, 'workspace': self.workspace}
        self.model = _string(embedder.model_id, 'embedding model', 256)
        self._pin = None
        self._pin_lock = Lock()
        self._retention_generation = None
        self._identity = None
        self._served_index = backend.index
        if backend.vector_field != 'vector':
            raise ValueError('authoritative index requires vector field named vector')
        if type(backend.dimension) is not int or not 1 <= backend.dimension <= 4096:
            raise ValueError('authority vector dimension must be 1 through 4096')

    @property
    def schema(self):
        if self._historical_lexical:
            return _HISTORICAL_LEXICAL_SCHEMA
        if self._conflict_resolution:
            return _CONFLICT_SCHEMA
        return _OPERATIONAL_SCHEMA if self._operational else SCHEMA

    @property
    def revision_retention_generation(self):
        """Verified per-revision retention generation, or ``legacy``."""
        if self._retention_generation is None:
            self.verify()
        return (_REVISION_RETENTION_SCHEMA if self._retention_generation
                else 'legacy')

    @property
    def _categories(self):
        return _OPERATIONAL_CATEGORIES if self._operational else _CATEGORIES

    @classmethod
    def from_environment(cls, env, namespace, workspace):
        operational = env.get(PREFIX + 'OPERATIONAL', 'false')
        if operational not in ('true', 'false'):
            raise ValueError('OpenSearch authority OPERATIONAL must be true or false')
        historical_lexical = env.get(PREFIX + 'HISTORICAL_LEXICAL', 'false')
        if historical_lexical not in ('true', 'false'):
            raise ValueError('OpenSearch authority HISTORICAL_LEXICAL must be true or false')
        conflict_resolution = env.get(PREFIX + 'CONFLICT_RESOLUTION', 'false')
        if conflict_resolution not in ('true', 'false'):
            raise ValueError('OpenSearch authority CONFLICT_RESOLUTION must be true or false')
        if env.get('PALIMPSEST_NATIVE_VECTOR_BACKEND'):
            raise ValueError('authoritative OpenSearch does not accept a separate vector backend')
        if not env.get('REMOTE_GPU_EMBEDDING_URL') or not env.get('REMOTE_GPU_EMBEDDING_MODEL'):
            raise ValueError('authoritative OpenSearch requires an explicit embedding endpoint and model')
        env_keys = {'URL', 'INDEX', 'DIMENSION', 'API_KEY', 'USERNAME', 'PASSWORD', 'AUTH_MODE',
                    'CA_FILE', 'TIMEOUT', 'ALLOW_REMOTE'}
        cli_keys = {'READ_TOKEN', 'WRITE_TOKEN', 'WRITER_LABEL', 'CREDENTIAL_INDEX', 'OPERATIONAL',
                    'HISTORICAL_LEXICAL', 'CONFLICT_RESOLUTION', 'MAINTENANCE_READ_TOKEN',
                    'MAINTENANCE_WRITE_TOKEN'}
        if any(k.startswith(PREFIX) and k[len(PREFIX):] not in env_keys | cli_keys for k in env):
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
        return cls(backend, RemoteGPUEmbeddingProvider.from_environment(environ=env), namespace, workspace,
                   operational=operational == 'true', historical_lexical=historical_lexical == 'true',
                   conflict_resolution=conflict_resolution == 'true')

    def _mapping(self):
        fields: dict[str, dict] = {key: {'type': 'keyword'} for key in ('namespace', 'workspace', 'entity_keys',
                  'state', 'category', 'model', 'source', 'creation_digest')}
        fields.update(content={'type': 'text'}, revision={'type': 'integer'},
                      expires_at={'type': 'date'}, retention_request_id={'type': 'keyword'},
                      retention_receipt={'type': 'object', 'enabled': False},
                      revision_retention={'type': 'object', 'enabled': False},
                      revision_expiry={'type': 'date'},
                      revision_retention_request={'type': 'keyword'},
                      updated_at={'type': 'date'},
                      valid_from={'type': 'date'}, valid_to={'type': 'date'},
                      history={'type': 'object', 'enabled': False},
                      correction_events={'type': 'object', 'enabled': False},
                      temporal_history={'type': 'nested', 'properties': {
                          'revision': {'type': 'integer'}, 'valid_from': {'type': 'date'},
                          'valid_to': {'type': 'date'},
                          'redacted': {'type': 'boolean'},
                          'content_sha256': {'type': 'keyword'}, 'vector': {
                              'type': 'knn_vector', 'dimension': self.backend.dimension,
                              'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'cosinesimil'}}}},
                      vector={'type': 'knn_vector', 'dimension': self.backend.dimension,
                              'method': {'name': 'hnsw', 'engine': 'lucene', 'space_type': 'cosinesimil'}})
        if self._historical_lexical:
            fields['temporal_history']['properties'].update(
                content={'type': 'text'}, start_us={'type': 'long'}, end_us={'type': 'long'},
                is_canary={'type': 'boolean'})
        if self._conflict_resolution:
            # Reviewed decision state: keyword filters for recall admission and
            # stored-only events for the audit trail, never indexed content.
            fields.update(conflict_status={'type': 'keyword'}, conflict_group={'type': 'keyword'},
                          conflict_members={'type': 'keyword'},
                          conflict_events={'type': 'object', 'enabled': False},
                          conflict_receipts={'type': 'object', 'enabled': False})
        return {'dynamic': 'strict', '_meta': {'schema': self.schema, 'model': self.model,
                                                'revision_retention': _REVISION_RETENTION_SCHEMA,
                                                **self.scope}, 'properties': fields}

    def _check_mapping(self, result, *, allow_legacy=False):
        if not isinstance(result, dict) or len(result) != 1:
            raise ValueError('authority requires exactly one concrete OpenSearch index')
        concrete_name = next(iter(result))
        if not isinstance(concrete_name, str) or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,254}', concrete_name):
            raise ValueError('authority concrete index identity is malformed')
        index = _verification_object(result[concrete_name])
        alias_binding = concrete_name != self.backend.index
        if alias_binding:
            aliases = self.backend._request('GET', '/_alias/' + self.backend.index, root=True)
            if not isinstance(aliases, dict) or set(aliases) != {concrete_name}:
                raise ValueError('authority alias must resolve to exactly one concrete index')
            alias_config = aliases[concrete_name].get('aliases', {}).get(self.backend.index)
            if (not isinstance(alias_config, dict) or alias_config.get('is_write_index') is not True
                    or any(key in alias_config for key in ('filter', 'routing', 'index_routing', 'search_routing'))):
                raise ValueError('authority alias must be an unfiltered, unrouted write alias')
            if index.get('aliases', {}).get(self.backend.index) != alias_config:
                raise ValueError('authority alias and concrete-index metadata disagree')
        elif index.get('aliases'):
            raise ValueError('concrete authority index must not have aliases')
        self._served_index = concrete_name
        mapping = _verification_object(index.get('mappings', {}))
        settings = _verification_object(index.get('settings', {}))
        settings = _verification_object(settings.get('index', {}))
        expected = self._mapping()
        fields = dict(_verification_object(mapping.get('properties', {})))
        if 'vector' in fields:
            fields['vector'] = _canonical_field_mapping(fields['vector'])
        if isinstance(fields.get('temporal_history'), dict):
            history_field = dict(fields['temporal_history'])
            history_properties = dict(_verification_object(history_field.get('properties', {})))
            if 'vector' in history_properties:
                history_properties['vector'] = _canonical_field_mapping(history_properties['vector'])
            history_field['properties'] = history_properties
            fields['temporal_history'] = history_field
        upgradeable = ('history', 'temporal_history', 'valid_from', 'valid_to', 'expires_at',
                       'retention_request_id', 'retention_receipt', 'correction_events', 'revision_retention',
                       'revision_expiry', 'revision_retention_request')
        expected_nested = expected['properties']['temporal_history']['properties']
        actual_nested = fields.get('temporal_history', {}).get('properties', {})
        nested_missing = ({key for key in ('redacted', 'content_sha256')
                           if key not in actual_nested}
                          if isinstance(actual_nested, dict) else set())
        if nested_missing:
            expected['properties']['temporal_history'] = {
                **expected['properties']['temporal_history'],
                'properties': {key: value for key, value in expected_nested.items()
                               if key not in nested_missing}}
        legacy = bool(nested_missing)
        for mask in range(1, 1 if self._operational or self._historical_lexical
                          or self._conflict_resolution else 1 << len(upgradeable)):
            removed = {key for index, key in enumerate(upgradeable) if mask & (1 << index)}
            if fields == {key: value for key, value in expected['properties'].items() if key not in removed}:
                legacy = True
                break
        observed_meta = mapping.get('_meta')
        legacy_meta = {key: value for key, value in expected['_meta'].items()
                       if key != 'revision_retention'}
        prior_conflict_meta = {**expected['_meta'], 'schema': 'palimpsest-authority-v4-conflict'}
        conflict_legacy = bool(
            self._conflict_resolution
            and fields == {key: value for key, value in expected['properties'].items()
                           if key != 'conflict_receipts'}
            and observed_meta == prior_conflict_meta)
        generation = (isinstance(observed_meta, dict)
                      and observed_meta.get('revision_retention') == _REVISION_RETENTION_SCHEMA)
        self._retention_generation = generation
        allowed_meta = (expected['_meta'], legacy_meta)
        if self._conflict_resolution and conflict_legacy:
            allowed_meta = (*allowed_meta, prior_conflict_meta)
        if (observed_meta not in allowed_meta
                or mapping.get('dynamic') != 'strict'
                or not (fields == expected['properties'] or legacy or conflict_legacy)):
            raise ValueError('OpenSearch authority index schema, model or scope does not match')
        legacy = legacy or conflict_legacy
        derived_source = _verification_object(settings.get('knn.derived_source', {}))
        derived = settings.get('knn.derived_source.enabled', derived_source.get('enabled'))
        routing = _verification_object(mapping.get('_routing', {}))
        knn = settings.get('knn')
        if (routing.get('required', False) is not False
                or (knn is not True and knn != 'true')
                or (derived is not False and derived != 'false')):
            raise ValueError('OpenSearch authority index settings do not match')
        if legacy and not allow_legacy:
            raise RuntimeError('OpenSearch authority mapping requires --initialize-authority history upgrade')
        return settings.get('uuid'), legacy

    def verify(self):
        result = self.backend._request('GET', '')
        index_id, _ = self._check_mapping(result)
        verified_schema = result[self._served_index]['mappings']['_meta']['schema']
        root = _verification_object(self.backend._request('GET', '/', root=True))
        version = _verification_object(root.get('version', {}))
        cluster_id = root.get('cluster_uuid')
        cluster_name = root.get('cluster_name')
        if version.get('distribution') != 'opensearch' or any(
                not isinstance(value, str) or not re.fullmatch(r'[\w-]{1,128}', value, re.ASCII)
                or value == '_na_' for value in (index_id, cluster_id)):
            raise ValueError('unverified OpenSearch authority identity')
        if not isinstance(cluster_name, str) or not 0 < len(cluster_name) <= 128:
            raise ValueError('unverified OpenSearch authority identity')
        with self._pin_lock:
            observed = (cluster_id, index_id)
            if self._pin is None:
                self._pin = observed
            elif self._pin != observed:
                raise RuntimeError('OpenSearch authority index or cluster changed; restart only after operator verification')
            self._identity = {'cluster_name': cluster_name, 'cluster_uuid': cluster_id,
                              'index': self._served_index, 'index_uuid': index_id}
            accept_index = getattr(self.backend, '_accept_verified_concrete_index', None)
            if callable(accept_index):
                accept_index(self._served_index)
        return verified_schema

    def identity(self):
        """Return the verified concrete cluster and index identity."""
        self.verify()
        return dict(self._identity)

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
            if legacy or not self._retention_generation:
                existing_fields = result[self._served_index].get('mappings', {}).get('properties', {})
                properties = {}
                if legacy:
                    properties = {key: self._mapping()['properties'][key]
                                  for key in ('history', 'temporal_history', 'valid_from', 'valid_to',
                                              'expires_at', 'retention_request_id', 'retention_receipt',
                                              'correction_events', 'revision_retention', 'revision_expiry',
                                              'revision_retention_request')
                                  if key not in existing_fields}
                    if self._conflict_resolution and 'conflict_receipts' not in existing_fields:
                        properties['conflict_receipts'] = self._mapping()['properties']['conflict_receipts']
                    existing_temporal = existing_fields.get('temporal_history', {})
                    existing_nested = (existing_temporal.get('properties', {})
                                       if isinstance(existing_temporal, dict) else {})
                    if 'temporal_history' in existing_fields:
                        if any(key not in existing_nested for key in
                               ('redacted', 'content_sha256')):
                            properties['temporal_history'] = \
                                self._mapping()['properties']['temporal_history']
                body = {'properties': properties}
                if legacy or not self._retention_generation:
                    # Explicit initialization publishes the verified mapping generation.
                    body['_meta'] = self._mapping()['_meta']
                reply = self.backend._request('PUT', '/_mapping', body)
                if not isinstance(reply, dict) or reply.get('acknowledged') is not True:
                    raise RuntimeError('OpenSearch did not acknowledge authority history mapping upgrade')
            self.verify()

    def _vector(self, text):
        return list(batch_vectors(self.embedder.embed([text]), 1, self.model, self.backend.dimension)[0])

    def _active(self, content, source, category, revision, creation_digest, history=None, valid_from=None, valid_to=None, expires_at=None):
        _string(content, 'content', _MAX_TEXT)
        _string(source, 'source', 256)
        if category not in self._categories:
            raise ValueError('unsupported authoritative memory category')
        return {**self.scope, 'state': 'active', 'revision': revision, 'updated_at': _now(),
                'valid_from': valid_from or _now(), 'valid_to': valid_to, 'expires_at': expires_at,
                'revision_retention': [], 'revision_expiry': [], 'revision_retention_request': [],
                'creation_digest': creation_digest, 'content': content, 'source': source,
                'category': category, 'history': list(history or []), 'temporal_history': [],
                'entity_keys': [e.casefold() for e in extract_entities(content)],
                'model': self.model, 'vector': self._vector(content)}

    def _read(self, ident):
        if not isinstance(ident, str) or not _ID.fullmatch(ident):
            raise ValueError('invalid memory id')
        result = self.backend._request('GET', '/_doc/' + ident, allow_not_found=True)
        if (isinstance(result, dict) and result.get('found') is False and result.get('_id') == ident
                and result.get('_index') == self._served_index
                and not {'_source', 'fields', 'error'}.intersection(result)):
            return None
        if not self._current(result, ident, active_only=False):
            raise RuntimeError('invalid OpenSearch authority readback')
        return result

    def _current(self, doc, ident, *, active_only=True):
        if not isinstance(doc, dict) or doc.get('_index') != self._served_index or doc.get('_id') != ident or doc.get('found') is not True:
            return False
        row = doc.get('_source')
        if (not isinstance(row, dict) or any(row.get(k) != v for k, v in self.scope.items())
                or type(row.get('revision')) is not int or row['revision'] < 1
                or type(doc.get('_seq_no')) is not int or doc['_seq_no'] < 0
                or type(doc.get('_primary_term')) is not int or doc['_primary_term'] < 1):
            return False
        if row.get('state') == 'forgotten':
            return not active_only
        if row.get('state') == 'expired':
            receipt = row.get('retention_receipt')
            return (not active_only and isinstance(row.get('expires_at'), str)
                    and instant_value(row['expires_at']) is not None
                    and isinstance(row.get('retention_request_id'), str)
                    and _ID.fullmatch(row['retention_request_id']) is not None
                    and isinstance(receipt, dict) and isinstance(receipt.get('digest'), str)
                    and _ID.fullmatch(receipt['digest']) is not None and type(receipt.get('count')) is int
                    and 1 <= receipt['count'] <= _RETENTION_BATCH_MAX)
        if row.get('state') == 'revision_deleted':
            if active_only or not self._valid_deleted_tip(row):
                return False
            deleted_tip = True
        else:
            deleted_tip = False
            if not (row.get('state') == 'active' and row.get('model') == self.model
                    and isinstance(row.get('content'), str) and 0 < len(row['content']) <= _MAX_TEXT
                    and isinstance(row.get('category'), str) and row['category'] in self._categories
                    and isinstance(row.get('entity_keys'), list)
                    and len(row['entity_keys']) <= 16 and all(isinstance(e, str) for e in row['entity_keys'])
                    and isinstance(row.get('source'), str) and 0 < len(row['source']) <= 256
                    and isinstance(row.get('updated_at'), str) and 0 < len(row['updated_at']) <= 64
                    and (row.get('valid_from') is None or
                         (isinstance(row.get('valid_from'), str) and 0 < len(row['valid_from']) <= 64))
                    and (row.get('valid_to') is None or isinstance(row.get('valid_to'), str))
                    and (row.get('expires_at') is None or
                         (isinstance(row.get('expires_at'), str) and instant_value(row['expires_at']) is not None))
                    and isinstance(row.get('creation_digest'), str) and _ID.fullmatch(row['creation_digest'])):
                return False
        history = row.get('history', [])
        if (not isinstance(history, list) or len(history) > row['revision'] - 1
                or any(not self._valid_history_item(item) for item in history)):
            return False
        history_revision_order = [item['revision'] for item in history]
        if history_revision_order != sorted(set(history_revision_order)):
            return False
        temporal_history = row.get('temporal_history', [])
        events = row.get('correction_events', [])
        if (not isinstance(events, list) or len(events) > len(history)
                or any(not isinstance(e, dict) or set(e) != {'event_id', 'old_revision', 'new_revision',
                       'actor', 'request_id', 'request_digest', 'effective_at', 'created_at',
                       'old_source', 'source_ref', 'old_content_sha256', 'new_content_sha256'}
                       or not isinstance(e['event_id'], str) or not _ID.fullmatch(e['event_id'])
                       or type(e['old_revision']) is not int or type(e['new_revision']) is not int
                       or e['new_revision'] != e['old_revision'] + 1
                       or e['old_revision'] not in {h['revision'] for h in history}
                       or (e['actor'] is not None and (not isinstance(e['actor'], str) or not e['actor'].strip() or len(e['actor']) > 256))
                       or (e['request_id'] is not None and (not isinstance(e['request_id'], str) or not e['request_id'].strip() or len(e['request_id']) > 256))
                       or not isinstance(e['request_digest'], str) or not _ID.fullmatch(e['request_digest'])
                       or any(not isinstance(e[k], str) or not _ID.fullmatch(e[k]) for k in ('old_content_sha256', 'new_content_sha256'))
                       or any(not isinstance(e[k], str) or not e[k].strip() or len(e[k]) > 256 for k in ('old_source', 'source_ref'))
                       or instant_value(e['effective_at']) is None or instant_value(e['created_at']) is None
                       for e in events)
                or len({e['old_revision'] for e in events}) != len(events)
                or len([e['request_id'] for e in events if e['request_id'] is not None]) != len({e['request_id'] for e in events if e['request_id'] is not None})):
            return False
        snapshots = [*history, row]
        pairs = {before['revision']: (before, after) for before, after in pairwise(snapshots)}
        for event in events:
            pair = pairs.get(event['old_revision'])
            if pair is None:
                return False
            before, after = pair
            if (event['new_revision'] > after['revision'] or event['old_source'] != before['source']
                    or event['source_ref'] != after['source']
                    or event['old_content_sha256'] != self._snapshot_sha256(before)
                    or event['new_content_sha256'] != self._snapshot_sha256(after)):
                return False
        policies = row.get('revision_retention', [])
        if (not isinstance(policies, list) or len(policies) > row['revision']
                or any(not self._valid_revision_policy(item, row) for item in policies)
                or len({item['revision'] for item in policies}) != len(policies)):
            return False
        history_revisions = {item['revision'] for item in history}
        if 'history' in row and any(
                item['revision'] not in history_revisions | {row['revision']}
                for item in policies):
            return False
        if not self._valid_revision_expiry(row, policies):
            return False
        revision_requests = row.get('revision_retention_request', [])
        if (not isinstance(revision_requests, list) or len(revision_requests) > len(policies)
                or any(not isinstance(value, str) or not _ID.fullmatch(value)
                       for value in revision_requests)
                or len(set(revision_requests)) != len(revision_requests)):
            return False
        expected_requests = sorted({item['request_id'] for item in policies
                                    if item['request_id'] is not None})
        if sorted(revision_requests) != expected_requests:
            return False
        snapshots_by_revision = {item['revision']: item for item in history}
        temporal_fields = {'revision', 'valid_from', 'valid_to', 'vector'}
        if self._historical_lexical:
            temporal_fields.update(('content', 'start_us', 'end_us', 'is_canary'))
        redacted_fields = {'revision', 'valid_from', 'valid_to', 'redacted', 'content_sha256'}
        temporal_revisions = [item.get('revision') for item in temporal_history if isinstance(item, dict)] if isinstance(temporal_history, list) else []
        if (not isinstance(temporal_history, list) or len(temporal_history) > len(history)
                or len(temporal_revisions) != len(temporal_history)
                or any(type(revision) is not int for revision in temporal_revisions)
                or len(temporal_revisions) != len(set(temporal_revisions))
                or any(not isinstance(item, dict)
                       or (set(item) != temporal_fields and not (
                           set(item) == redacted_fields and item.get('redacted') is True
                           and isinstance(item.get('content_sha256'), str)
                           and _ID.fullmatch(item['content_sha256']) is not None))
                       or item.get('revision') not in history_revisions
                       or (self._historical_lexical and item.get('redacted') is not True
                           and not self._valid_historical_lexical(
                               item, snapshots_by_revision[item['revision']]))
                       or not isinstance(item.get('valid_from'), str)
                       or (item.get('valid_to') is not None and not isinstance(item.get('valid_to'), str))
                       for item in temporal_history)):
            return False
        try:
            if not deleted_tip:
                unit_vector(row.get('vector'), self.backend.dimension)
            for item in temporal_history:
                if item.get('redacted') is not True:
                    unit_vector(item['vector'], self.backend.dimension)
        except ValueError:
            return False
        return True

    @staticmethod
    def _snapshot_sha256(snapshot):
        if snapshot.get('redacted') is True:
            return snapshot.get('content_sha256')
        content = snapshot.get('content')
        if isinstance(content, str):
            return hashlib.sha256(content.encode('utf-8')).hexdigest()
        return snapshot.get('content_sha256')

    def _valid_history_item(self, item):
        if not isinstance(item, dict) or type(item.get('revision')) is not int or item['revision'] < 1:
            return False
        if (not isinstance(item.get('updated_at'), str) or not 0 < len(item['updated_at']) <= 64
                or not isinstance(item.get('source'), str) or not 0 < len(item['source']) <= 256
                or not isinstance(item.get('category'), str) or item['category'] not in self._categories):
            return False
        if set(item) == _HISTORY_FIELDS:
            return (isinstance(item.get('content'), str) and 0 < len(item['content']) <= _MAX_TEXT)
        return (set(item) == _REDACTED_FIELDS and item.get('redacted') is True
                and isinstance(item.get('content_sha256'), str)
                and _ID.fullmatch(item['content_sha256']) is not None)

    def _valid_revision_policy(self, item, row):
        if not isinstance(item, dict) or set(item) != _REVISION_POLICY_FIELDS:
            return False
        if (type(item.get('revision')) is not int or not 1 <= item['revision'] <= row['revision']
                or item.get('policy') not in _REVISION_POLICIES
                or item.get('status') not in _REVISION_POLICY_STATES
                or not isinstance(item.get('expires_at'), str)
                or instant_value(item['expires_at']) is None
                or not isinstance(item.get('updated_at'), str) or not 0 < len(item['updated_at']) <= 64
                or not isinstance(item.get('content_sha256'), str)
                or _ID.fullmatch(item['content_sha256']) is None):
            return False
        request_id, digest = item.get('request_id'), item.get('request_digest')
        if item['status'] == 'pending':
            return request_id is None and digest is None
        if (not isinstance(request_id, str) or _ID.fullmatch(request_id) is None
                or not isinstance(digest, str) or _ID.fullmatch(digest) is None):
            return False
        return ((item['policy'] == 'suppress' and item['status'] == 'suppressed')
                or (item['policy'] == 'delete' and item['status'] == 'deleted'))

    @staticmethod
    def _valid_revision_expiry(row, policies):
        expected = sorted(item['expires_at'] for item in policies if item['status'] == 'pending')
        actual = row.get('revision_expiry', [])
        if not isinstance(actual, list) or any(not isinstance(value, str) for value in actual):
            return False
        if any(instant_value(value) is None for value in actual):
            return False
        return sorted(actual) == expected

    @staticmethod
    def _valid_deleted_tip(row):
        return (not {'content', 'vector'}.intersection(row)
                and isinstance(row.get('source'), str) and 0 < len(row['source']) <= 256
                and isinstance(row.get('category'), str)
                and isinstance(row.get('updated_at'), str) and 0 < len(row['updated_at']) <= 64
                and isinstance(row.get('content_sha256'), str)
                and _ID.fullmatch(row['content_sha256']) is not None
                and isinstance(row.get('creation_digest'), str)
                and _ID.fullmatch(row['creation_digest']) is not None)

    @staticmethod
    def _public(ident, row):
        return {'id': ident, **{key: row[key] for key in ('namespace', 'workspace', 'revision', 'updated_at', 'content', 'source', 'category')},
                'entities': row['entity_keys'], 'status': 'active'}

    @staticmethod
    def _revision_policy(row, revision):
        for item in row.get('revision_retention', []):
            if item.get('revision') == revision:
                return item
        return None

    @staticmethod
    def _record_expired(row, now=None):
        """The top-level record deadline, independent of revision policies."""
        expiry = instant_value(row.get('expires_at'))
        clock = instant_value(now or _now())
        return expiry is not None and (clock is None or expiry <= clock)

    @classmethod
    def _revision_recallable(cls, row, revision=None, now=None):
        """Whether content for the exact revision may be returned.

        A missing policy means the revision is not retained-scoped. A pending
        policy applies its own deadline; applied ``suppress``/``delete`` and
        any unknown state fail closed.
        """
        revision = row.get('revision') if revision is None else revision
        if row.get('state') == 'revision_deleted' and revision == row.get('revision'):
            return False
        policy = cls._revision_policy(row, revision)
        if policy is None:
            return True
        if policy.get('status') != 'pending':
            return False
        deadline = instant_value(policy.get('expires_at'))
        clock = instant_value(now or _now())
        return deadline is not None and clock is not None and deadline > clock

    @classmethod
    def _revision_evidence_state(cls, row, revision, now=None):
        """Classify the exact revision for provenance/evidence reads."""
        policy = cls._revision_policy(row, revision)
        if policy is None:
            return 'available'
        if policy.get('status') == 'deleted':
            return 'redacted'
        if policy.get('status') == 'pending':
            deadline = instant_value(policy.get('expires_at'))
            clock = instant_value(now or _now())
            return ('available' if deadline is not None and clock is not None and deadline > clock
                    else 'withheld')
        return 'withheld'

    @classmethod
    def _not_expired(cls, row, now=None, revision=None):
        if cls._record_expired(row, now):
            return False
        return cls._revision_recallable(row, revision, now)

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

    def remember(self, content, source, category='general', request_id=None, *, t_valid=None):
        _string(content, 'content', _MAX_TEXT)
        _string(source, 'source', 256)
        _string(category, 'category', 32)
        explicit_validity = _temporal_value(t_valid, 't_valid') if t_valid is not None else None
        self.verify()
        digest = (_digest(content, source, category) if explicit_validity is None
                  else _digest(content, source, category, explicit_validity))
        if request_id is None:
            ident = uuid.uuid4().hex
        else:
            ident = _digest(self.namespace, self.workspace, _string(request_id, 'request id', 256))
            current = self._read(ident)
            if current is not None:
                return self._replay(ident, digest, current)
        valid_from = explicit_validity or _now()
        row = self._active(content, source, category, 1, digest, valid_from=valid_from)
        try:
            self._write(ident, row)
        except WriteConflict:
            if request_id is None:
                raise
            return self._replay(ident, digest, self._read(ident))
        return self._public(ident, row)

    def request_ident(self, request_id):
        """Return the deterministic record id bound to an explicit request id."""
        return _digest(self.namespace, self.workspace, _string(request_id, 'request id', 256))

    def promotion_effect_state(self, request_id, *, content, source, category):
        """Read-only classification of the exact record a remember() targets.

        Protected recovery and read-only receipts use this to distinguish an
        effect that was never applied (``absent``) from one that was applied and
        later superseded/forgotten/expired/redacted or is unreadable/mismatched.
        It never creates, repairs or overwrites a record and never treats the
        deterministic request id alone as evidence of an effect.
        """
        if (not isinstance(content, str) or not content.strip() or len(content) > _MAX_TEXT
                or not isinstance(source, str) or not source.strip() or len(source) > 256
                or not isinstance(category, str) or category not in self._categories):
            return {'confirmed': False, 'state': 'unconfirmed', 'memory_id': None,
                    'revision': None, 'status': None}
        try:
            ident = self.request_ident(request_id)
            expected_digest = _digest(content, source, category)
            self.verify()
            current = self._read(ident)
        except (RuntimeError, ValueError, TypeError, KeyError):
            return {'confirmed': False, 'state': 'unconfirmed', 'memory_id': None,
                    'revision': None, 'status': None}
        if current is None:
            return {'confirmed': False, 'state': 'absent', 'memory_id': ident,
                    'revision': None, 'status': None}
        row = current['_source']
        revision = row.get('revision')
        base = {'memory_id': ident, 'revision': revision if type(revision) is int else None}
        state = row.get('state')
        if state == 'active':
            if (revision == 1 and row.get('content') == content
                    and row.get('source') == source and row.get('category') == category
                    and row.get('creation_digest') == expected_digest):
                return {**base, 'confirmed': True, 'state': 'active_revision_1',
                        'status': 'active'}
            if type(revision) is int and revision > 1:
                content_sha = hashlib.sha256(content.encode('utf-8')).hexdigest()
                history = row.get('history') if isinstance(row.get('history'), list) else []
                exact = any(
                    isinstance(item, dict) and item.get('revision') == 1
                    and item.get('source') == source and item.get('category') == category
                    and ((item.get('redacted') is not True and item.get('content') == content)
                         or (item.get('redacted') is True
                             and item.get('content_sha256') == content_sha))
                    for item in history)
                if exact:
                    return {**base, 'confirmed': False, 'state': 'superseded',
                            'status': 'active'}
            return {**base, 'confirmed': False, 'state': 'mismatch', 'status': state}
        if state == 'forgotten':
            return {**base, 'confirmed': False, 'state': 'forgotten', 'status': 'deleted'}
        if state == 'expired':
            return {**base, 'confirmed': False, 'state': 'expired', 'status': state}
        if state == 'revision_deleted':
            return {**base, 'confirmed': False, 'state': 'redacted',
                    'status': 'revision_deleted'}
        return {**base, 'confirmed': False, 'state': 'unconfirmed',
                'status': state if isinstance(state, str) else None}

    def withdraw_request(self, request_id):
        """Withdraw the active record bound to an exact request id, if present."""
        ident = self.request_ident(request_id)
        document = self._read(ident)
        if document is None or not self._current(document, ident):
            return {'id': ident, 'status': 'absent'}
        return {**self.forget(ident, document['_source']['revision']), 'status': 'withdrawn'}

    def remember_derived(self, content, source, category, request_id):
        """Materialize a deterministic derived projection under an exact request id.

        Unlike :meth:`remember`, a previously withdrawn (forgotten) derived
        record is re-materialized at the next revision so that a document
        snapshot which re-adds an entry becomes recallable again. Active
        records replay only when the projection digest matches. Expired or
        redaction-tombstoned records are refused; retention semantics are never
        weakened. Intended for projections the caller can derive again exactly,
        not for caller-authored memories.
        """
        _string(content, 'content', _MAX_TEXT)
        _string(source, 'source', 256)
        _string(category, 'category', 32)
        if category not in self._categories:
            raise ValueError('unsupported authoritative memory category')
        digest = _digest(content, source, category)
        ident = self.request_ident(request_id)
        for _attempt in range(2):
            self.verify()
            current = self._read(ident)
            if current is None:
                row = self._active(content, source, category, 1, digest)
                try:
                    self._write(ident, row)
                except WriteConflict:
                    continue
                return self._public(ident, row)
            existing = current['_source']
            if self._current(current, ident):
                if (existing.get('creation_digest') != digest
                        or not self._not_expired(existing)):
                    raise ValueError('request id is already bound; inspect the original record')
                return self._public(ident, existing)
            if existing.get('state') != 'forgotten':
                raise ValueError('request id is already bound; inspect the original record')
            row = self._active(content, source, category, existing['revision'] + 1, digest)
            try:
                self._write(ident, row, current)
            except WriteConflict:
                continue
            return self._public(ident, row)
        raise RuntimeError('derived recall entry could not be materialized; inspect before retrying')


    def _replay(self, ident, digest, current):
        if (not self._current(current, ident) or not self._not_expired(current['_source'])
                or current['_source'].get('creation_digest') != digest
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

    def correct(self, ident, content, source, expected_revision, *, t_valid=None, actor=None,
                request_id=None, expires_at=None, retention_policy=None):
        """CAS correction and event; exact per-record retries work only while its revision remains current.

        A correction is a new revision. It inherits no deadline or revision
        policy unless the caller supplies both ``expires_at`` and
        ``retention_policy`` for this revision.
        """
        if actor is not None:
            _string(actor, 'actor', 256)
        if request_id is not None:
            _string(request_id, 'request id', 256)
        if (expires_at is None) != (retention_policy is None):
            raise ValueError('correction retention requires both expires_at and retention policy')
        explicit_expiry = _temporal_value(expires_at, 'expires_at') if expires_at is not None else None
        if retention_policy is not None and retention_policy not in _REVISION_POLICIES:
            raise ValueError('unsupported correction retention policy')
        if retention_policy is not None:
            self.verify()
            if not self._retention_generation:
                raise ValueError('revision retention requires the current mapping generation; '
                                 'run --initialize-authority')
        _string(content, 'content', _MAX_TEXT)
        _string(source, 'source', 256)
        explicit = _temporal_value(t_valid, 't_valid') if t_valid is not None else None
        request_digest = _digest(ident, content, source, expected_revision, explicit, actor,
                                 explicit_expiry, retention_policy)
        self.verify()
        prior = self._read(ident)
        if prior is not None and prior['_source']['state'] == 'active' and request_id is not None:
            for event in prior['_source'].get('correction_events', []):
                if event['request_id'] == request_id:
                    if (event['request_digest'] != request_digest or prior['_source']['revision'] != event['new_revision']
                            or not self._not_expired(prior['_source']) or prior['_source']['content'] != content
                            or prior['_source']['source'] != source
                            or prior['_source']['updated_at'] != event['created_at']
                            or prior['_source']['valid_from'] != event['effective_at']
                            or prior['_source']['entity_keys'] != [e.casefold() for e in extract_entities(content)]):
                        raise WriteConflict('correction request already bound; inspect before retrying')
                    return self._public(ident, prior['_source'])
        current = self._at_revision(ident, expected_revision)
        old = current['_source']
        effective = explicit or _now()
        effective_value, old_start = instant_value(effective), instant_value(old.get('valid_from'))
        old_end = instant_value(old['valid_to']) if old.get('valid_to') is not None else None
        if effective_value is None or (old.get('valid_from') is not None and
                (old_start is None or effective_value < old_start)) or (
                old_end is not None and effective_value >= old_end):
            raise ValueError('correction effective time must fall within the current validity interval')
        history = [*old.get('history', []), {
            'revision': old['revision'], 'updated_at': old['updated_at'], 'content': old['content'],
            'source': old['source'], 'category': old['category'],
        }]
        temporal_history = list(old.get('temporal_history', []))
        if old_start is not None:
            snapshot = {'revision': old['revision'], 'valid_from': old['valid_from'],
                        'valid_to': effective, 'vector': old['vector']}
            if self._historical_lexical:
                snapshot.update(self._historical_lexical_fields(snapshot, old))
            temporal_history.append(snapshot)
        row = self._active(content, source, old['category'], expected_revision + 1,
                           old['creation_digest'], history, effective, old.get('valid_to'), None)
        policies = [dict(item) for item in old.get('revision_retention', [])]
        if retention_policy is not None:
            policies.append({'revision': expected_revision + 1, 'expires_at': explicit_expiry,
                             'policy': retention_policy, 'status': 'pending',
                             'request_id': None, 'request_digest': None,
                             'updated_at': row['updated_at'],
                             'content_sha256': hashlib.sha256(content.encode('utf-8')).hexdigest()})
        row['revision_retention'] = policies
        row['revision_expiry'] = sorted(item['expires_at'] for item in policies
                                        if item['status'] == 'pending')
        row['revision_retention_request'] = sorted(
            {item['request_id'] for item in policies if item['request_id'] is not None})
        row['temporal_history'] = temporal_history
        row['correction_events'] = [*old.get('correction_events', []), {
            'event_id': uuid.uuid4().hex, 'old_revision': expected_revision,
            'new_revision': expected_revision + 1, 'actor': actor, 'request_id': request_id,
            'request_digest': request_digest, 'effective_at': effective, 'created_at': row['updated_at'],
            'old_source': old['source'], 'source_ref': source,
            'old_content_sha256': hashlib.sha256(old['content'].encode('utf-8')).hexdigest(),
            'new_content_sha256': hashlib.sha256(content.encode('utf-8')).hexdigest()}]
        if len(json.dumps([history, temporal_history, row['correction_events']], ensure_ascii=False).encode('utf-8')) > _MAX_HISTORY_BYTES:
            raise ValueError('memory history capacity exceeded')
        self._write(ident, row, current)
        return self._public(ident, row)

    def _forget_digest(self, ident, expected_revision, actor, token):
        return _digest(_FORGET_VERSION, 'forget', self.namespace, self.workspace, ident,
                       expected_revision, expected_revision + 1, actor, token)

    def _forget_receipt(self, ident, expected_revision, actor, token):
        return {'contract_version': _FORGET_VERSION, 'operation': 'forget',
                'scope': dict(self.scope), 'target': ident,
                'expected_revision': expected_revision, 'revision': expected_revision + 1,
                'actor': actor, 'digest': self._forget_digest(ident, expected_revision, actor, token)}

    @staticmethod
    def _forget_result(ident, request_id, receipt):
        return {'id': ident, 'status': 'deleted', 'revision': receipt['revision'],
                'request_id': request_id, 'receipt': copy.deepcopy(receipt)}

    def _forget_request_token(self, request_id):
        return _digest(self.namespace, self.workspace,
                       _string(request_id, 'request id', 256))

    def _forget_token_targets(self, token):
        # Parent-era tombstones may predate operation claim documents. Refuse
        # their request IDs on another target; concurrent new operations are
        # additionally serialized by the atomic claim document.
        response = self.backend._request('POST', '/_search?allow_partial_search_results=false', {
            'size': 2, '_source': False, 'track_total_hits': False,
            'query': {'bool': {'filter': [
                {'term': {'namespace': self.namespace}},
                {'term': {'workspace': self.workspace}},
                {'term': {'state': 'forgotten'}},
                {'term': {'retention_request_id': token}}]}},
        })
        if not complete_search_execution(response):
            raise RuntimeError('OpenSearch forget receipt search was incomplete')
        hits = response.get('hits', {}).get('hits') if isinstance(response, dict) else None
        if not isinstance(hits, list) or len(hits) > 1:
            raise RuntimeError('OpenSearch forget receipt search was ambiguous or incomplete')
        targets = []
        for hit in hits:
            if (not isinstance(hit, dict) or hit.get('_index') != self._served_index
                    or not isinstance(hit.get('_id'), str) or not _ID.fullmatch(hit['_id'])):
                raise RuntimeError('invalid OpenSearch forget receipt search hit')
            targets.append(hit['_id'])
        return targets

    def _forget_claim_id(self, token):
        return _digest(_FORGET_VERSION, 'claim', self.namespace, self.workspace, token)

    @staticmethod
    def _valid_forget_actor(actor):
        return (actor is None or (isinstance(actor, str) and bool(actor.strip())
                                  and len(actor) <= 256 and '\x00' not in actor))

    def _valid_forget_receipt(self, receipt, ident, expected_revision, actor, token):
        return (isinstance(receipt, dict) and set(receipt) == _FORGET_RECEIPT_FIELDS
                and receipt.get('contract_version') == _FORGET_VERSION
                and receipt.get('operation') == 'forget'
                and receipt.get('scope') == self.scope
                and receipt.get('target') == ident
                and type(receipt.get('expected_revision')) is int
                and receipt.get('expected_revision') == expected_revision
                and type(receipt.get('revision')) is int
                and receipt.get('revision') == expected_revision + 1
                and receipt.get('actor') == actor
                and receipt.get('digest') == self._forget_digest(
                    ident, expected_revision, actor, token))

    def _read_forget_claim(self, claim_id):
        result = self.backend._request('GET', '/_doc/' + claim_id, allow_not_found=True)
        if (isinstance(result, dict) and result.get('found') is False
                and result.get('_id') == claim_id and result.get('_index') == self._served_index
                and not {'_source', 'fields', 'error'}.intersection(result)):
            return None
        if (not isinstance(result, dict) or result.get('_index') != self._served_index
                or result.get('_id') != claim_id or result.get('found') is not True
                or type(result.get('_seq_no')) is not int or result['_seq_no'] < 0
                or type(result.get('_primary_term')) is not int or result['_primary_term'] < 1):
            raise RuntimeError('invalid OpenSearch forget claim readback')
        row = result.get('_source')
        if (not isinstance(row, dict) or set(row) != _FORGET_CLAIM_FIELDS
                or row.get('namespace') != self.namespace or row.get('workspace') != self.workspace
                or row.get('state') != _FORGET_CLAIM_STATE
                or not isinstance(row.get('updated_at'), str)
                or not 0 < len(row['updated_at']) <= 64
                or not isinstance(row.get('retention_request_id'), str)
                or not _ID.fullmatch(row['retention_request_id'])):
            raise RuntimeError('invalid OpenSearch forget claim readback')
        receipt = row.get('retention_receipt')
        if (not isinstance(receipt, dict) or set(receipt) != _FORGET_RECEIPT_FIELDS
                or receipt.get('contract_version') != _FORGET_VERSION
                or receipt.get('operation') != 'forget'
                or receipt.get('scope') != self.scope
                or not isinstance(receipt.get('target'), str)
                or not _ID.fullmatch(receipt['target'])
                or type(receipt.get('expected_revision')) is not int
                or receipt['expected_revision'] < 1
                or type(receipt.get('revision')) is not int
                or receipt['revision'] != receipt['expected_revision'] + 1
                or not self._valid_forget_actor(receipt.get('actor'))
                or not isinstance(receipt.get('digest'), str)
                or not _ID.fullmatch(receipt['digest'])
                or receipt['digest'] != self._forget_digest(
                    receipt['target'], receipt['expected_revision'], receipt.get('actor'),
                    row['retention_request_id'])):
            raise RuntimeError('invalid OpenSearch forget claim readback')
        return result

    def _claim_forget(self, ident, expected_revision, actor, token, receipt):
        """Atomically reserve one request ID authority-wide before its tombstone CAS."""
        claim_id = self._forget_claim_id(token)
        claim = {'namespace': self.namespace, 'workspace': self.workspace,
                 'state': _FORGET_CLAIM_STATE, 'updated_at': _now(),
                 'retention_request_id': token, 'retention_receipt': copy.deepcopy(receipt)}
        self.verify()
        path = f'/_create/{claim_id}?refresh=wait_for&wait_for_active_shards=all'
        try:
            response = self.backend._request('PUT', path, claim, allow_conflict=True)
        except WriteConflict:
            existing = self._read_forget_claim(claim_id)
            if existing is None:
                raise RuntimeError('OpenSearch forget claim conflict could not be read back') from None
            row = existing['_source']
            stored = row['retention_receipt']
            if (row['retention_request_id'] == token
                    and stored.get('target') == ident
                    and stored.get('expected_revision') == expected_revision
                    and stored.get('actor') == actor
                    and stored.get('digest') == receipt.get('digest')):
                return
            raise ValueError('memory not available') from None
        self.backend._lifecycle_ack(response, claim_id, ('created',))
        self.verify()
        persisted = self._read_forget_claim(claim_id)
        if (persisted is None
                or any(persisted[k] != response[k] for k in ('_seq_no', '_primary_term'))
                or persisted['_source'] != claim):
            raise RuntimeError('OpenSearch forget claim could not be confirmed by readback; '
                               'inspect before retrying')

    def _replay_forget(self, ident, expected_revision, request_id, actor, token, current):
        row = current['_source']
        receipt = row.get('retention_receipt')
        if (set(row) != _FORGET_TOMBSTONE_FIELDS
                or row.get('state') != 'forgotten' or not self._current(current, ident, active_only=False)
                or row.get('retention_request_id') != token
                or not self._valid_forget_receipt(receipt, ident, expected_revision, actor, token)
                or row.get('revision') != expected_revision + 1):
            raise ValueError('memory not available')
        return self._forget_result(ident, request_id, receipt)

    def forget_receipt(self, ident, expected_revision, request_id, *, actor=None):
        """Read-only reconciliation of one exact actor/scope/target/revision receipt.

        Never tombstones or repairs state. A missing, legacy, malformed or
        mismatched receipt is refused without changing the authority.
        """
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError('expected_revision must be a positive integer')
        if actor is None:
            raise ValueError('memory not available')
        _string(actor, 'actor', 256)
        token = self._forget_request_token(request_id)
        self.verify()
        current = self._read(ident)
        if current is None:
            raise ValueError('memory not available')
        return self._replay_forget(ident, expected_revision, request_id, actor, token, current)

    def forget(self, ident, expected_revision, request_id=None, *, actor=None):
        """Tombstone a revision, optionally binding a replayable operation receipt."""
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError('expected_revision must be a positive integer')
        if actor is not None:
            _string(actor, 'actor', 256)
        if request_id is None:
            current = self._at_revision(ident, expected_revision)
            row = {**self.scope, 'state': 'forgotten', 'revision': expected_revision + 1,
                   'updated_at': _now()}
            self._write(ident, row, current)
            return {'id': ident, 'status': 'deleted', 'revision': row['revision']}
        token = self._forget_request_token(request_id)
        self.verify()
        current = self._read(ident)
        if current is not None and current['_source'].get('state') == 'forgotten':
            return self._replay_forget(ident, expected_revision, request_id, actor, token, current)
        if current is None or not self._current(current, ident):
            raise ValueError('memory not available')
        if current['_source']['revision'] != expected_revision:
            raise WriteConflict('memory revision changed; inspect before retrying')
        targets = self._forget_token_targets(token)
        if targets:
            raise ValueError('memory not available')
        receipt = self._forget_receipt(ident, expected_revision, actor, token)
        self._claim_forget(ident, expected_revision, actor, token, receipt)
        row = {**self.scope, 'state': 'forgotten', 'revision': expected_revision + 1,
               'updated_at': _now(), 'retention_request_id': token, 'retention_receipt': receipt}
        try:
            self._write(ident, row, current)
        except WriteConflict as conflict:
            latest = self._read(ident)
            if latest is not None and latest['_source'].get('state') == 'forgotten':
                try:
                    return self._replay_forget(ident, expected_revision, request_id, actor,
                                               token, latest)
                except ValueError:
                    pass
            raise conflict
        return self._forget_result(ident, request_id, receipt)

    def set_retention(self, ident, expires_at, *, expected_revision):
        """Set soft expiry; recall suppression is distinct from payload erasure."""
        expiry = _temporal_value(expires_at, 'expires_at')
        current = self._at_revision(ident, expected_revision)
        old = current['_source']
        if not self._not_expired(old):
            raise ValueError('expired memory cannot be changed')
        row = {**old, 'revision': expected_revision + 1, 'updated_at': _now(), 'expires_at': expiry}
        self._write(ident, row, current)
        return {'id': ident, 'expires_at': expiry, 'revision': row['revision']}

    def set_revision_retention(self, ident, revision, expires_at, policy, *, expected_revision):
        """Attach an independent retention policy to one retained revision.

        The record-wide ``expires_at``/``set_retention`` contract is unchanged.
        A correction is a new revision and inherits neither a deadline nor a
        prior revision's policy.
        """
        if policy not in _REVISION_POLICIES:
            raise ValueError('unsupported revision retention policy')
        expiry = _temporal_value(expires_at, 'expires_at')
        if type(revision) is not int or revision < 1:
            raise ValueError('revision retention requires a retained revision')
        self.verify()
        if not self._retention_generation:
            raise ValueError('revision retention requires the current mapping generation; '
                             'run --initialize-authority')
        current = self._at_revision(ident, expected_revision)
        old = current['_source']
        if old.get('state') != 'active' or not self._not_expired(old):
            raise ValueError('memory not available')
        content_sha256 = self._revision_content_hash(old, revision)
        policies = [dict(item) for item in old.get('revision_retention', [])]
        existing = next((item for item in policies if item['revision'] == revision), None)
        if existing is not None and existing['status'] != 'pending':
            raise ValueError('revision retention is already applied')
        entry = {'revision': revision, 'expires_at': expiry, 'policy': policy,
                 'status': 'pending', 'request_id': None, 'request_digest': None,
                 'updated_at': _now(), 'content_sha256': content_sha256}
        policies = [item for item in policies if item['revision'] != revision] + [entry]
        policies.sort(key=lambda item: item['revision'])
        row = {**old, 'updated_at': _now(), 'revision_retention': policies,
               'revision_expiry': sorted(item['expires_at'] for item in policies
                                         if item['status'] == 'pending'),
               'revision_retention_request': sorted(
                   {item['request_id'] for item in policies if item['request_id'] is not None})}
        self._write(ident, row, current)
        return {'id': ident, 'revision': revision, 'expires_at': expiry,
                'policy': policy, 'revision_status': 'pending',
                'document_revision': row['revision']}

    def release_revision_retention(self, ident, revision, *, expected_revision,
                                   policy_version=_REVISION_RETENTION_VERSION):
        """Release a pending or suppressed policy from exactly one revision.

        A physical deletion cannot be released: the payload is gone and
        pretending otherwise would revive a tombstone. Releasing never changes
        another revision's deadline, and the write is confirmed by exact
        readback under the caller's CAS revision.
        """
        if policy_version != _REVISION_RETENTION_VERSION:
            raise ValueError('unsupported revision retention policy version')
        if type(revision) is not int or revision < 1:
            raise ValueError('revision retention requires a retained revision')
        self.verify()
        if not self._retention_generation:
            raise ValueError('revision retention requires the current mapping generation; '
                             'run --initialize-authority')
        current = self._read(ident)
        if current is None or not self._current(current, ident, active_only=False):
            raise ValueError('memory not available')
        if current['_source']['revision'] != expected_revision:
            raise WriteConflict('memory revision changed; inspect before retrying')
        old = current['_source']
        if old.get('state') == 'revision_deleted':
            raise ValueError('a physically deleted revision cannot be released or revived')
        policies = [dict(item) for item in old.get('revision_retention', [])]
        target = next((item for item in policies if item['revision'] == revision), None)
        if target is None:
            raise ValueError('revision retention is not set for this revision')
        if target['status'] == 'deleted':
            raise ValueError('a physically deleted revision cannot be released or revived')
        retained = [item for item in policies if item['revision'] != revision]
        row = {**old, 'updated_at': _now(), 'revision_retention': retained,
               'revision_expiry': sorted(item['expires_at'] for item in retained
                                         if item['status'] == 'pending'),
               'revision_retention_request': sorted(
                   {item['request_id'] for item in retained if item['request_id'] is not None})}
        self._write(ident, row, current)
        persisted = self._read(ident)
        if (persisted is None or persisted['_source'] != row
                or any(item['revision'] == revision
                       for item in persisted['_source'].get('revision_retention', []))):
            raise RuntimeError('OpenSearch revision release could not be confirmed by readback')
        return {'id': ident, 'revision': revision, 'policy': target['policy'],
                'revision_status': 'released', 'document_revision': row['revision']}

    def _revision_content_hash(self, row, revision):
        if revision == row.get('revision') and row.get('state') == 'active':
            content = row.get('content')
            return (hashlib.sha256(content.encode('utf-8')).hexdigest()
                    if isinstance(content, str) and content else None)
        for item in row.get('history', []):
            if item.get('revision') == revision:
                return self._snapshot_sha256(item)
        raise ValueError('revision is not retained in the authority chain')

    def _revision_retention_candidates(self, now):
        filters: list[dict] = [{'term': {key: value}} for key, value in
                               {**self.scope, 'model': self.model}.items()]
        filters.append({'terms': {'state': ['active', 'revision_deleted']}})
        filters.append({'range': {'revision_expiry': {'lte': now}}})
        scan_limit = _RETENTION_BATCH_MAX + _RETENTION_CUTOFF_LOOKAHEAD
        ranks = self._hits({'bool': {'filter': filters}}, scan_limit + 1,
                           sort=[{'updated_at': 'asc'}, {'_doc': 'asc'}])
        if len(ranks) > scan_limit:
            raise ValueError('revision retention preview exceeds bounded batch; narrow the expiry set')
        ids = list(ranks)
        docs = self._recall_docs(ids, include_history=True)
        selected = []
        clock = instant_value(now)
        for ident, doc in zip(ids, docs, strict=True):
            if not isinstance(doc, dict) or not doc.get('found'):
                continue
            row = doc.get('_source', {})
            state = row.get('state')
            if (not self._current(doc, ident, active_only=(state != 'revision_deleted'))
                    or ranks[ident][1:] != (doc['_seq_no'], doc['_primary_term'])):
                if any(policy.get('status') == 'pending' and
                       clock is not None and
                       instant_value(policy.get('expires_at')) is not None and
                       instant_value(policy['expires_at']) <= clock
                       for policy in row.get('revision_retention', [])):
                    raise RuntimeError('invalid OpenSearch authority readback')
                continue
            for policy in row.get('revision_retention', []):
                if policy['status'] != 'pending':
                    continue
                deadline = instant_value(policy['expires_at'])
                if deadline is not None and clock is not None and deadline <= clock:
                    selected.append((ident, doc, policy))
                    if len(selected) > _RETENTION_BATCH_MAX:
                        raise ValueError('revision retention preview exceeds bounded batch; narrow the expiry set')
        return selected

    def revision_retention_preview(self, now=None, policy_version=_REVISION_RETENTION_VERSION):
        """Read-only, bounded per-revision retention preview; no payloads returned."""
        if policy_version != _REVISION_RETENTION_VERSION:
            raise ValueError('unsupported revision retention policy version')
        timestamp = _temporal_value(now, 'now') if now is not None else _now()
        self.verify()
        selected = self._revision_retention_candidates(timestamp)
        self.verify()
        return self._preview_revision_selected(timestamp, policy_version, selected)

    def _preview_revision_selected(self, timestamp, policy_version, selected):
        fingerprint = [[ident, doc['_source']['revision'], policy['revision'],
                        policy['expires_at'], policy['policy'], doc['_seq_no'],
                        doc['_primary_term']] for ident, doc, policy in selected]
        digest = hashlib.sha256(json.dumps([self.scope, self._pin, timestamp, policy_version, fingerprint],
                                           sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return {'contract_version': _REVISION_RETENTION_VERSION, 'policy_version': policy_version,
                'scope': dict(self.scope), 'now': timestamp,
                'counts': {'scoped': len(selected), 'eligible': len(selected)},
                'items': [{'id': ident, 'revision': policy['revision'],
                           'expires_at': policy['expires_at'], 'policy': policy['policy']}
                          for ident, _, policy in selected],
                'preview_hash': digest}

    def _revision_requests(self, request_token):
        filters = [{'term': {key: value}} for key, value in
                   {**self.scope, 'model': self.model}.items()]
        filters.append({'term': {'revision_retention_request': request_token}})
        ranks = self._hits({'bool': {'filter': filters}}, _RETENTION_BATCH_MAX + 1,
                           sort=[{'updated_at': 'asc'}, {'_doc': 'asc'}])
        if not ranks:
            return []
        docs = self._recall_docs(list(ranks), include_history=True)
        found = []
        for ident, doc in zip(list(ranks), docs, strict=True):
            if not isinstance(doc, dict) or not doc.get('found'):
                continue
            if not self._current(doc, ident,
                                 active_only=(doc['_source'].get('state') != 'revision_deleted')):
                continue
            found.append((ident, doc))
        return found

    def _redact_revision(self, row, revision, content_sha256):
        if revision == row.get('revision') and row.get('state') == 'active':
            redacted = {**row, 'state': 'revision_deleted', 'updated_at': _now(),
                        'content_sha256': content_sha256}
            for key in ('content', 'vector', 'entity_keys'):
                redacted.pop(key, None)
            return redacted
        found = False
        history = []
        for item in row.get('history', []):
            if item.get('revision') == revision:
                found = True
                history.append({'revision': item['revision'], 'updated_at': item['updated_at'],
                                'source': item['source'], 'category': item['category'],
                                'redacted': True, 'content_sha256': content_sha256})
            else:
                history.append(item)
        if not found:
            raise ValueError('revision is not retained in the authority chain')
        temporal_history = []
        for item in row.get('temporal_history', []):
            if item.get('revision') == revision:
                temporal_history.append({'revision': item['revision'],
                                         'valid_from': item['valid_from'],
                                         'valid_to': item.get('valid_to'),
                                         'redacted': True,
                                         'content_sha256': content_sha256})
            else:
                temporal_history.append(item)
        return {**row, 'history': history, 'temporal_history': temporal_history,
                'updated_at': _now()}

    def revision_retention_execute(self, now, policy_version, preview_hash, confirmed, request_id):
        """Suppress or redact due retained revisions with per-document CAS.

        Suppression keeps the payload and only excludes the revision from
        recall. Deletion removes that revision's content and vectors while
        retaining hashes, events and lineage so the chain still verifies.
        Replays with the same request id and plan are no-ops; a partial run is
        resumed from the persisted per-revision request token.
        """
        _string(request_id, 'request id', 256)
        if not isinstance(preview_hash, str) or len(preview_hash) != 64 or not _ID.fullmatch(preview_hash):
            raise ValueError('invalid preview hash')
        if confirmed is not True:
            raise ValueError('revision retention execution requires confirmed=true')
        timestamp = _temporal_value(now, 'now')
        if policy_version != _REVISION_RETENTION_VERSION:
            raise ValueError('unsupported revision retention policy version')
        request_token = _digest(self.namespace, self.workspace, request_id)
        digest = _digest(timestamp, policy_version, preview_hash)
        existing = self._revision_requests(request_token)
        previous_policies = [policy for _, doc in existing
                             for policy in doc['_source'].get('revision_retention', [])
                             if policy['request_id'] == request_token]
        if previous_policies:
            if any(policy['request_digest'] != digest for policy in previous_policies):
                raise ValueError('revision retention request id is already bound to another plan')
            pending = [policy for policy in previous_policies if policy['status'] == 'pending']
            if not pending:
                return self._revision_result(request_id, previous_policies)
            selected = [(ident, doc, policy) for ident, doc in existing
                        for policy in doc['_source'].get('revision_retention', [])
                        if policy['request_id'] == request_token and policy['status'] == 'pending']
        else:
            selected = self._revision_retention_candidates(timestamp)
            preview = self._preview_revision_selected(timestamp, policy_version, selected)
            if preview['preview_hash'] != preview_hash:
                raise ValueError('revision retention preview changed; preview again before confirming')
        for ident, current, policy in selected:
            old = current['_source']
            if old.get('state') == 'revision_deleted' and policy['revision'] == old.get('revision'):
                raise ValueError('revision retention would make the retained chain unverifiable')
            row = {**old, 'revision_retention': [dict(item) for item in old['revision_retention']]}
            target = next(item for item in row['revision_retention']
                          if item['revision'] == policy['revision'])
            if target['status'] != 'pending' or target['expires_at'] != policy['expires_at']:
                raise ValueError('revision retention preview changed; preview again before confirming')
            if policy['policy'] == 'delete':
                row = self._redact_revision(row, policy['revision'], policy['content_sha256'])
                target = next(item for item in row['revision_retention']
                              if item['revision'] == policy['revision'])
                target['status'] = 'deleted'
            else:
                target['status'] = 'suppressed'
            target.update(request_id=request_token, request_digest=digest, updated_at=_now())
            row['revision_expiry'] = sorted(item['expires_at'] for item in row['revision_retention']
                                            if item['status'] == 'pending')
            row['revision_retention_request'] = sorted(
                {item['request_id'] for item in row['revision_retention']
                 if item['request_id'] is not None})
            simulated = {'_index': self._served_index, '_id': ident, 'found': True,
                         '_seq_no': current['_seq_no'], '_primary_term': current['_primary_term'],
                         '_source': row}
            if not self._current(simulated, ident, active_only=False):
                raise ValueError('revision retention would make the retained chain unverifiable')
            try:
                self._write(ident, row, current)
            except WriteConflict:
                raise ValueError('revision retention preview changed; preview again before confirming') from None
        found = self._revision_requests(request_token)
        policies = [policy for _, doc in found
                    for policy in doc['_source'].get('revision_retention', [])
                    if policy['request_id'] == request_token]
        if not policies:
            return {'request_id': request_id, 'status': 'applied',
                    'counts': {'suppressed': 0, 'deleted': 0, 'expected': 0}}
        return self._revision_result(request_id, policies)

    @staticmethod
    def _revision_result(request_id, policies):
        pending = sum(policy['status'] == 'pending' for policy in policies)
        return {'request_id': request_id, 'status': 'partial' if pending else 'applied',
                'counts': {'suppressed': sum(policy['status'] == 'suppressed' for policy in policies),
                           'deleted': sum(policy['status'] == 'deleted' for policy in policies),
                           'expected': len(policies)}}

    @staticmethod
    def _expiry_filter():
        # The indexed date is millisecond-resolution. Keep the entire current
        # bucket for discovery; realtime readback decides the exact cutoff.
        bucket = aware_timestamp(_now(), 'observed_at').isoformat(timespec='milliseconds')
        return {'bool': {'should': [
            {'bool': {'must_not': [{'exists': {'field': 'expires_at'}}]}},
            {'range': {'expires_at': {'gte': bucket}}},
        ], 'minimum_should_match': 1}}

    def _active_filters(self, *, include_revision_deleted=False):
        scope = {**self.scope, 'model': self.model}
        filters = [{'term': {key: value}} for key, value in scope.items()]
        if include_revision_deleted:
            filters.append({'terms': {'state': ['active', 'revision_deleted']}})
        else:
            filters.append({'term': {'state': 'active'}})
        filters.append(self._expiry_filter())
        return filters

    def _retention_candidates(self, now):
        filters: list[dict] = [{'term': {key: value}} for key, value in
                                {**self.scope, 'state': 'active', 'model': self.model}.items()]
        filters.append({'range': {'expires_at': {'lte': now}}})
        # Indexed expiration dates round to milliseconds. Even at an exact
        # millisecond cutoff, discovery can include later instants in the same
        # bucket. Read a bounded additional window, then cap the exact due set.
        # Never truncate that window: the omitted hits could be due.
        scan_limit = _RETENTION_BATCH_MAX + _RETENTION_CUTOFF_LOOKAHEAD
        ranks = self._hits({'bool': {'filter': filters}}, scan_limit + 1,
                           sort=[{'updated_at': 'asc'}, {'_doc': 'asc'}])
        if len(ranks) > scan_limit:
            raise ValueError('retention preview exceeds bounded batch; narrow the expiry set')
        ids = list(ranks)
        docs = self._recall_docs(ids, include_history=False)
        selected = []
        clock = instant_value(now)
        for ident, doc in zip(ids, docs, strict=True):
            if not self._current(doc, ident) or ranks[ident][1:] != (doc['_seq_no'], doc['_primary_term']):
                continue
            row = doc['_source']
            expiry = instant_value(row.get('expires_at'))
            if expiry is not None and clock is not None and expiry <= clock:
                selected.append((ident, doc))
                if len(selected) > _RETENTION_BATCH_MAX:
                    raise ValueError('retention preview exceeds bounded batch; narrow the expiry set')
        return selected

    def retention_preview(self, now=None, policy_version=_RETENTION_VERSION):
        """Read-only, bounded preview; record payloads are never returned."""
        if policy_version != _RETENTION_VERSION:
            raise ValueError('unsupported retention policy version')
        timestamp = _temporal_value(now, 'now') if now is not None else _now()
        self.verify()
        selected = self._retention_candidates(timestamp)
        self.verify()
        return self._preview_selected(timestamp, policy_version, selected)

    def _preview_selected(self, timestamp, policy_version, selected):
        fingerprint = [[ident, doc['_source']['revision'], doc['_source']['expires_at'],
                        doc['_seq_no'], doc['_primary_term']] for ident, doc in selected]
        digest = hashlib.sha256(json.dumps([self.scope, self._pin, timestamp, policy_version, fingerprint],
                                           sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return {'contract_version': _RETENTION_VERSION, 'policy_version': policy_version,
                'scope': dict(self.scope), 'now': timestamp,
                'counts': {'scoped': len(selected), 'eligible': len(selected)},
                'items': [{'id': ident, 'revision': doc['_source']['revision'],
                           'expires_at': doc['_source']['expires_at']} for ident, doc in selected],
                'preview_hash': digest}

    def retention_execute(self, now, policy_version, preview_hash, confirmed, request_id):
        """Apply a preview using per-document CAS and payload-free tombstones."""
        _string(request_id, 'request id', 256)
        if not isinstance(preview_hash, str) or len(preview_hash) != 64 or not _ID.fullmatch(preview_hash):
            raise ValueError('invalid preview hash')
        if confirmed is not True:
            raise ValueError('retention execution requires confirmed=true')
        timestamp = _temporal_value(now, 'now')
        if policy_version != _RETENTION_VERSION:
            raise ValueError('unsupported retention policy version')
        # A retry must validate exactly the same evidence as the read-only
        # receipt endpoint. Inconsistent or incomplete readback must not
        # become either a "partial" success or permission to plan new writes.
        from palimpsest.opensearch_retention_receipt import retention_receipt

        request_token = _digest(self.namespace, self.workspace, request_id)
        digest = _digest(timestamp, policy_version, preview_hash)
        prior = retention_receipt(self, request_id)
        if prior['status'] != 'not_found':
            if prior['receipt_digest'] != digest:
                raise ValueError('retention request id is already bound to another preview')
            return {'request_id': request_id, 'status': prior['status'],
                    'counts': {'tombstoned': prior['counts']['tombstoned']}}
        selected = self._retention_candidates(timestamp)
        preview = self._preview_selected(timestamp, policy_version, selected)
        if preview['preview_hash'] != preview_hash:
            raise ValueError('retention preview changed; preview again before confirming')
        for ident, current in selected:
            old = current['_source']
            tombstone = {**self.scope, 'state': 'expired', 'revision': old['revision'] + 1,
                         'updated_at': _now(), 'expires_at': old['expires_at'],
                         'retention_request_id': request_token,
                         'retention_receipt': {'digest': digest, 'count': len(selected)}}
            try:
                self._write(ident, tombstone, current)
            except WriteConflict:
                raise ValueError('retention preview changed; preview again before confirming') from None
        return {'request_id': request_id, 'status': 'applied',
                'counts': {'tombstoned': len(selected)}}

    def inspect(self, ident):
        self.verify()
        current = self._read(ident)
        self.verify()
        if current is None or not self._current(current, ident) or not self._not_expired(current['_source']):
            raise ValueError('memory not available')
        row = self._public(ident, current['_source'])
        row['history'] = [item for item in current['_source'].get('history', [])
                          if self._revision_evidence_state(
                              current['_source'], item['revision']) != 'withheld']
        # Conflict state is reviewed metadata, not content; the losing claim
        # stays inspectable while recall withholds it.
        row['conflict_status'] = current['_source'].get('conflict_status')
        row['conflict_group'] = current['_source'].get('conflict_group')
        return row

    def browse(self, limit=20, offset=0, *, sources=None):
        """Bounded, newest-first active library, with authoritative readback."""
        if type(limit) is not int or not 1 <= limit <= 25 or type(offset) is not int or not 0 <= offset <= 1000:
            raise ValueError('invalid browse window')
        if sources is not None:
            if not isinstance(sources, list) or not 1 <= len(sources) <= 2:
                raise ValueError('invalid browse sources')
            for source in sources:
                _string(source, 'source', 256)
        self.verify()
        query = {'bool': {'filter': self._active_filters()}}
        sort = [{'updated_at': 'desc'}, {'_doc': 'asc'}]
        counts = {}
        if sources is None:
            ranks = self._hits(query, limit + 1, offset=offset, sort=sort)
        else:
            # post_filter applies the indexed keyword predicate to hits but not
            # aggregations. Count the whole active window in the same search;
            # unrelated memories never need realtime readback or serialization.
            body = {'query': query, 'post_filter': {'terms': {'source': sources}},
                    'aggs': {'scope': {'filter': {'match_all': {}}}}, 'track_total_hits': True,
                    'size': limit, 'from': offset, 'sort': sort, '_source': False, 'seq_no_primary_term': True}
            response = self.backend._request('POST', '/_search?allow_partial_search_results=false', body)
            ranks = self._search_ranks(response, limit)
            total = response['hits'].get('total', {})
            matched = total.get('value')
            scope = response.get('aggregations', {}).get('scope', {}).get('doc_count')
            if (total.get('relation') != 'eq' or type(matched) is not int or type(scope) is not int
                    or not 0 <= matched <= scope or len(ranks) != min(limit, max(0, matched - offset))
                    or len(ranks) != len(response['hits']['hits'])):
                raise RuntimeError('incomplete source browse counts')
            counts = {'scope_count': scope, 'matched_count': matched}
        ids = list(ranks)[:limit]
        rows = []
        for ident, doc in zip(ids, self._recall_docs(ids), strict=True):
            if (self._current(doc, ident) and self._not_expired(doc['_source'])
                    and ranks[ident][1:] == (doc['_seq_no'], doc['_primary_term'])):
                rows.append(self._public(ident, doc['_source']))
        self.verify()
        if sources is not None:
            if len(rows) != len(ids) or any(row['source'] not in sources for row in rows):
                raise RuntimeError('source browse changed during readback')
            more = offset + limit < counts['matched_count']
        else:
            more = len(ranks) > limit
        return {'results': rows, 'next_offset': offset + limit if more and offset + limit <= 1000 else None,
                **counts}

    def _hits(self, query, size, *, offset=0, sort=None):
        body = {'size': size, '_source': False, 'seq_no_primary_term': True, 'query': query}
        if sort is not None:
            body.update({'from': offset, 'sort': sort})
        response = self.backend._request('POST', '/_search?allow_partial_search_results=false',
                                         body)
        return self._search_ranks(response, size)

    def _search_ranks(self, response, size):
        if not complete_search_execution(response):
            raise RuntimeError('OpenSearch recall was incomplete')
        hits = response.get('hits', {}).get('hits')
        if not isinstance(hits, list) or len(hits) > size:
            raise RuntimeError('invalid OpenSearch recall candidates')
        ranks = {}
        for position, hit in enumerate(hits, 1):
            ident = hit.get('_id')
            if (hit.get('_index') != self._served_index or not isinstance(ident, str) or not _ID.fullmatch(ident)
                    or type(hit.get('_seq_no')) is not int or type(hit.get('_primary_term')) is not int):
                raise RuntimeError('invalid OpenSearch recall candidate identity')
            ranks[ident] = (position, hit['_seq_no'], hit['_primary_term'])
        return ranks

    def _conflict_filters(self):
        """Discovery-level withholding; v1 indexes have no conflict state."""
        if not self._conflict_resolution:
            return []
        return [{'bool': {'must_not': [{'terms': {'conflict_status': list(_CONFLICT_BLOCKED)}}]}}]

    def _current_recall_eligible(self, doc, ident, *, prefetch, now=None):
        if not self._current(doc, ident) or not self._not_expired(doc['_source'], now):
            return False
        row = doc['_source']
        return (row['source'] != 'canary' and row.get('conflict_status') not in _CONFLICT_BLOCKED
                and (not prefetch or row['category'] in _PREFETCH_CATEGORIES))

    def _current_hybrid_eligible(self, doc, ident, *, prefetch, observed):
        point = instant_value(observed)
        return (point is not None and self._current_recall_eligible(doc, ident, prefetch=prefetch, now=observed)
                and self._temporal_eligible(doc['_source'], point, None, None))

    def _recall_current_source(self, ident):
        """Re-read a current recall source without copying retained history."""
        self.verify()
        doc, = self._recall_docs([ident])
        self.verify()
        if not self._current_hybrid_eligible(doc, ident, prefetch=False, observed=_now()):
            raise ValueError('memory not available for current recall')
        return self._public(ident, doc['_source'])

    def _search_relationships(self, query, limit=20, *, policy, prefetch=False) -> RelationshipRecall:
        """Private current-only recall; return only chains with fresh CAS witnesses."""
        result, _ = self._recall_relationship_witnesses(query, limit, policy=policy, prefetch=prefetch)
        return result

    def _search_relationship_packet(self, query, limit=20, *, policy, prefetch=False) -> _RelationshipWitnessPacket:
        """Project a private packet without exposing the traversal or rereading witnesses."""
        result, confirmed = self._recall_relationship_witnesses(query, limit, policy=policy, prefetch=prefetch)
        return _RelationshipWitnessPacket(
            rows=tuple(self._public(ident, confirmed[ident]['_source']) for ident in result.result_ids),
            chains=tuple(tuple(_RelationshipWitnessSelector(ident, confirmed[ident]['_source']['revision'])
                               for ident in chain.witness_ids) for chain in result.chains),
            truncation_reasons=result.truncation_reasons,
        )

    def _recall_relationship_witnesses(self, query, limit, *, policy, prefetch) -> tuple[RelationshipRecall, dict[str, dict]]:
        _string(query, 'query', _MAX_QUERY_SIZE)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('limit must be 1 through 20')
        if type(prefetch) is not bool:
            raise ValueError('prefetch must be a boolean')
        if isinstance(policy, dict) and 'max_sql_steps' in policy:
            raise ValueError('unsupported relationship_policy field')
        bounds = validate_policy(policy)
        del bounds['max_sql_steps']  # SQLite's default is not a native budget.
        cap = min(OPENSEARCH_RELATIONSHIP_CANDIDATE_MAX, bounds['max_work'])
        self.verify()
        now = _now()
        point = instant_value(now)
        if point is None:
            raise RuntimeError('invalid OpenSearch relationship recall clock')
        filters: list[dict] = [{'term': {key: value}} for key, value in
                               {**self.scope, 'state': 'active', 'model': self.model}.items()]
        filters.extend([{'bool': {'must_not': [{'term': {'source': 'canary'}}]}},
                        *self._conflict_filters(),
                        {'range': {'valid_from': {'lte': now}}}])
        if prefetch:
            filters.append({'terms': {'category': sorted(_PREFETCH_CATEGORIES)}})
        # The indexed dates have millisecond precision. Discover inclusively at
        # the upper boundary and enforce exact half-open bounds on readback.
        for field in ('valid_to', 'expires_at'):
            filters.append({'bool': {'should': [
                {'bool': {'must_not': [{'exists': {'field': field}}]}},
                {'range': {field: {'gte': now}}},
            ], 'minimum_should_match': 1}})
        candidates = self._hits({'bool': {'filter': filters}}, cap + 1, sort=[{'_doc': 'asc'}])
        if len(candidates) != max((rank[0] for rank in candidates.values()), default=0):
            raise RuntimeError('duplicate OpenSearch relationship candidates')
        ids = list(candidates)[:cap]
        incomplete = len(candidates) > cap
        admitted = {}

        def witness(ident, doc, version, observed_at, observed_point):
            if (not self._current_recall_eligible(doc, ident, prefetch=prefetch, now=observed_at)
                    or (doc['_seq_no'], doc['_primary_term']) != version):
                return None
            row = doc['_source']
            if not self._temporal_eligible(row, observed_point, None, None):
                return None
            try:
                return AdmittedCurrentWitness(ident, row['namespace'], row['workspace'],
                                              row['content'], tuple(row['entity_keys']))
            except ValueError:
                return None

        for ident, doc in zip(ids, self._recall_docs(ids), strict=True):
            projected = witness(ident, doc, candidates[ident][1:], now, point)
            if projected is None:
                # Do not infer subject uniqueness from an incomplete projection.
                incomplete = True
            else:
                admitted[ident] = projected
        result = recall_relationships(query, admitted.values(), namespace=self.namespace,
                                      workspace=self.workspace, policy=bounds, limit=limit,
                                      candidates_truncated=incomplete)
        # Result limits may omit intermediates. Re-read the union of complete
        # packets, not just result_ids, and never retry against a new version.
        witness_ids = list(dict.fromkeys(ident for chain in result.chains for ident in chain.witness_ids))
        # Identity verification and realtime readback do not form a snapshot.
        # Keep the witness-version read as the last backend observation.
        self.verify()
        final_docs = self._recall_docs(witness_ids)
        final_now = _now()
        final_point = instant_value(final_now)
        if final_point is None:
            raise RuntimeError('invalid OpenSearch relationship recall clock')
        confirmed = {ident: doc for ident, doc in zip(witness_ids, final_docs, strict=True)
                     if witness(ident, doc, candidates[ident][1:], final_now, final_point) == admitted[ident]}
        if len(confirmed) != len(witness_ids):
            chains = tuple(chain for chain in result.chains if all(ident in confirmed for ident in chain.witness_ids))
            supported = {ident for chain in chains for ident in chain.witness_ids}
            result = replace(result, chains=chains,
                             result_ids=tuple(ident for ident in result.result_ids if ident in supported),
                             truncation_reasons=tuple(sorted((*result.truncation_reasons, 'witness_revalidation'))))
        return result, confirmed

    @staticmethod
    def _full_query_supported(query, content):
        """Require full support-input coverage by one CAS-matched row after fusion."""
        return query_support_decision(query, [content], ordinary=True).supported

    def search(self, query, limit=5, *, prefetch=False, as_of=None, overlap_start=None, overlap_end=None):
        """Search current revisions normally, or retained revisions at a point/interval.

        Temporal timestamps require explicit UTC offsets. ``as_of`` is mutually
        exclusive with overlap bounds; intervals use SQLite's half-open
        ``[valid_from, valid_to)`` rule. Only records written with temporal
        metadata and retained revision vectors participate.
        """
        _string(query, 'query', _MAX_QUERY_SIZE)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('limit must be 1 through 20')
        bounds = overlap_bounds(overlap_start, overlap_end, as_of)
        point = aware_timestamp(as_of, 'as_of') if as_of is not None else None
        # Normalize the full request before any ranking, including chunking.
        support_query = normalize_query_support_input(query)
        if bounds is not None or point is not None:
            return self._search_temporal(support_query, limit, point, bounds, prefetch=prefetch)
        return self._search_current(support_query, limit, prefetch=prefetch)

    def _search_typo_current(self, query, policy, *, limit=5, prefetch=False):
        """Private opt-in lexical typo slice; native current state remains authority."""
        _string(query, 'query', _MAX_QUERY_SIZE)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('limit must be 1 through 20')
        if type(prefetch) is not bool:
            raise ValueError('prefetch must be a boolean')
        if isinstance(policy, dict) and 'max_sql_steps' in policy:
            raise ValueError('unsupported typo max_sql_steps for OpenSearch')
        validated = typo_fallback.validate_policy(policy, query, limit)
        work = typo_fallback.Work(validated['max_work'])
        selected = query_support_tokens(validated['terms'][0])[0]
        terms = tuple(dict.fromkeys(query_support_tokens(query)))
        self.verify()
        # The indexed date cannot distinguish instants in the same millisecond.
        # Keep the current bucket in discovery and check the exact interval below.
        observed = aware_timestamp(_now(), 'observed_at').isoformat(timespec='milliseconds')
        filters = [*self._active_filters(),
                   {'bool': {'must_not': [{'term': {'source': 'canary'}}]}},
                   *self._conflict_filters(),
                   {'range': {'valid_from': {'lte': observed}}},
                   {'bool': {'should': [
                       {'bool': {'must_not': [{'exists': {'field': 'valid_to'}}]}},
                       {'range': {'valid_to': {'gte': observed}}},
                   ], 'minimum_should_match': 1}}]
        if prefetch:
            filters.append({'terms': {'category': sorted(_PREFETCH_CATEGORIES)}})

        def phase(fallback):
            view = typo_fallback.QueryView(query, validated, work, fallback=fallback)
            # Match treats its input as text, not SQLite's FTS expression.
            # Require each term group, with alternatives only within a group.
            groups = []
            for term in terms:
                if fallback and term == selected:
                    # The generated variants are lowercase ASCII word tokens.
                    # A single term-set clause avoids a Boolean clause per form.
                    groups.append({'terms': {'content': view.forms}})
                else:
                    forms = query_candidate_tokens(term)
                    groups.append({'match': {'content': {'query': ' '.join(forms), 'operator': 'or'}}})
            body = {'bool': {'filter': filters, 'must': groups}}
            hits = self._hits(body, validated['candidate_limit'] + 1)
            ids = list(hits)[:validated['candidate_limit']]
            admitted = {}
            rows = []
            if ids:
                docs = self._recall_docs(ids)
                checked_at = _now()
                point = instant_value(checked_at)
                if point is None:
                    raise RuntimeError('invalid OpenSearch typo recall clock')
                for ident, doc in zip(ids, docs, strict=True):
                    if (not self._current_recall_eligible(doc, ident, prefetch=prefetch, now=checked_at)
                            or (doc['_seq_no'], doc['_primary_term']) != hits[ident][1:]):
                        continue
                    source = doc['_source']
                    if (not self._temporal_eligible(source, point, None, None)
                            or not query_support_decision(view.text(query), [view.text(source['content'])]).supported
                            or not view.literals_supported([source['content']])
                            or not view.names_supported(query, source.get('entity_keys', []))):
                        continue
                    admitted[ident] = doc
            self.verify()
            if admitted:
                # Recheck every admitted row, not only the first `limit`: losing
                # an early row must not displace an unchanged later one.
                confirmed = self._recall_docs(list(admitted))
                checked_at = _now()
                point = instant_value(checked_at)
                if point is None:
                    raise RuntimeError('invalid OpenSearch typo recall clock')
                for ident, doc in zip(admitted, confirmed, strict=True):
                    if doc == admitted[ident] and self._current_recall_eligible(
                            doc, ident, prefetch=prefetch, now=checked_at):
                        source = doc['_source']
                        if self._temporal_eligible(source, point, None, None):
                            rows.append(dict(self._public(ident, source), score=0.0))
                self.verify()
            return rows, view, len(hits), len(hits) > validated['candidate_limit']

        rows, _view, candidate_count, truncated = phase(False)
        method = 'exact'
        if not rows:
            rows, _view, candidate_count, truncated = phase(True)
            method = 'bounded-typo-fallback'
        metadata = dict(validated, method=method, fallback_attempted=method != 'exact',
                        candidates=min(validated['candidate_limit'], candidate_count),
                        candidate_limit_reached=truncated, candidate_window='bounded_not_exhaustive',
                        work=work.used, evidence_policy='single_fact_lexical_not_entailment'
                        if method != 'exact' else 'exact_authorized_packet')
        for row in rows[:limit]:
            row['retrieval_method'] = method
            row['typo_retrieval'] = metadata.copy()
        return rows[:limit]

    def _search_literal_candidates(self, query, limit, *, prefetch):
        """Retain raw BSC role text through bounded native candidate discovery."""
        # At most two literal labels (256 characters each) and one separator.
        _string(query, 'query', 513)
        if type(limit) is not int or not 1 <= limit <= _LITERAL_CANDIDATE_MAX:
            raise ValueError('invalid literal candidate limit')
        # Structured role values are literal data. A pair of function words has
        # no ordinary query signal, so mirror SQLite's literal lookup instead of
        # letting ordinary preparation filter the exact source out.
        literal = not query_candidate_tokens(query)
        return [row for row, _ in self._search_chunk(
            query, limit, prefetch=prefetch, channel_cap=_LITERAL_CANDIDATE_MAX, literal=literal)[:limit]]

    def _project_keyword_packet(self, query):
        """A technical keyword list may name two facets of one explicit entity.

        No predicate inference: only identifier lists, exact token coverage, and
        two independently current witnesses that each add a distinct keyword.
        Never use a partial packet to fill a short result window.
        """
        spec = project_keywords(query)
        if not spec:
            return []
        required, coverage = spec
        words = query.split()
        anchor = words[0].casefold()

        # Rank with the normal four channels, then require exact shared entity
        # and lexical coverage. The anchor query alone never admits a result.
        options = []
        for row, version in self._search_chunk(words[0], 8):
            terms = coverage(row)
            if anchor in terms and 1 < len(terms) < len(required):
                options.append((row, version, terms))
        for i, (a, av, left) in enumerate(options):
            for b, bv, right in options[i + 1:]:
                if left | right != required:
                    continue
                ids = [a['id'], b['id']]
                docs = self._recall_docs(ids)
                observed = _now()
                packet = []
                for row, version, doc in zip((a, b), (av, bv), docs, strict=True):
                    if not self._current_hybrid_eligible(doc, row['id'], prefetch=False, observed=observed):
                        return []
                    if (doc['_seq_no'], doc['_primary_term']) != version:
                        return []
                    current = self._public(row['id'], doc['_source'])
                    if any(row.get(k) != v for k, v in current.items()):
                        return []
                    packet.append(row)
                if not query_support_decision(query, [r['content'] for r in packet], ordinary=True).supported:
                    return []
                self.verify()
                return packet
        return []

    def _search_current(self, query, limit, *, prefetch):
        chunks = _query_chunks(query)
        if len(chunks) == 1:
            hits = self._search_chunk(chunks[0], limit, prefetch=prefetch)
            if hits or prefetch or limit < 2:
                return [row for row, _ in hits[:limit]]
            return self._project_keyword_packet(query)

        # Combine the strongest evidence per revision, without rewarding repeat
        # mentions. Re-read after the fan-out so an early hit cannot resurrect a
        # revision corrected or forgotten while a later chunk was searched.
        best = {}
        for chunk in chunks:
            for row, version in self._search_chunk(chunk, limit, prefetch=prefetch):
                key = (row['id'], version)
                if key not in best or row['score'] > best[key]['score']:
                    best[key] = row
        ids = list(dict.fromkeys(ident for ident, _ in best))
        rows = []
        docs = self._recall_docs(ids)
        observed = _now()
        for ident, doc in zip(ids, docs, strict=True):
            if self._current_hybrid_eligible(doc, ident, prefetch=prefetch, observed=observed):
                row = best.get((ident, (doc['_seq_no'], doc['_primary_term'])))
                if row is not None and self._full_query_supported(query, doc['_source']['content']):
                    rows.append(row)
        self.verify()
        return sorted(rows, key=lambda row: (-row['score'], row['id']))[:limit]

    @staticmethod
    def _temporal_revisions(row):
        temporal = {item['revision']: item for item in row.get('temporal_history', [])}
        history = row.get('history', [])
        # Use the same adjacent snapshots as correction-event validation. An
        # expiry-only update may renumber the successor without changing its
        # validity interval or retaining the original successor revision.
        successors = {before['revision']: after['revision'] for before, after in pairwise([*history, row])}
        starts, ends = {}, {}
        for event in row.get('correction_events', []):
            effective = instant_value(event['effective_at'])
            starts[successors[event['old_revision']]] = effective
            ends[event['old_revision']] = effective
        for item in history:
            revision = item['revision']
            if item.get('redacted') is True:
                continue
            validity = temporal.get(revision)
            # A predecessor needs a closed interval. Check both boundaries
            # against durable events for the exact revision, without repair.
            if validity is None or (end := instant_value(validity.get('valid_to'))) is None:
                continue
            if revision in ends and end != ends[revision]:
                continue
            if revision in starts and instant_value(validity.get('valid_from')) != starts[revision]:
                continue
            yield {**item, **validity}
        revision = row['revision']
        if (row.get('state') != 'revision_deleted' and row.get('redacted') is not True
                and (revision not in starts
                     or instant_value(row.get('valid_from')) == starts[revision])):
            yield row

    @staticmethod
    def _temporal_eligible(revision, point, start, end):
        if revision.get('source') == 'canary':
            return False
        first = instant_value(revision.get('valid_from'))
        last = instant_value(revision.get('valid_to'))
        if first is None or (revision.get('valid_to') is not None and last is None):
            return False
        if last is not None and first >= last:
            return False  # Empty validity intervals are never recallable.
        if point is not None:
            return first <= point and (last is None or point < last)
        return (end is None or first < end) and (start is None or last is None or last > start)

    def _revalidate_temporal_revision(self, ident, revision, content_sha256, *,
                                      as_of=None, overlap_start=None, overlap_end=None):
        """Check a selected temporal revision against fresh scoped, retained state."""
        return self._read_temporal_revision(ident, revision, content_sha256, as_of=as_of,
                                            overlap_start=overlap_start, overlap_end=overlap_end) is not None

    def _read_temporal_revision(self, ident, revision, content_sha256, *,
                                as_of=None, overlap_start=None, overlap_end=None):
        """Return the exact eligible revision's public fields from realtime authority readback."""
        bounds = overlap_bounds(overlap_start, overlap_end, as_of)
        point = aware_timestamp(as_of, 'as_of') if as_of is not None else None
        if ((point is None and bounds is None) or not isinstance(ident, str)
                or not _ID.fullmatch(ident) or type(revision) is not int or revision < 1
                or not isinstance(content_sha256, str) or not _ID.fullmatch(content_sha256)):
            return None
        self.verify()
        doc, = self._recall_docs([ident], include_history=True)
        self.verify()
        state = doc.get('_source', {}).get('state') if isinstance(doc, dict) else None
        if (not self._current(doc, ident, active_only=(state != 'revision_deleted'))
                or not self._not_expired(doc['_source'], revision=revision)):
            return None
        start = instant_value(bounds[0]) if bounds and bounds[0] else None
        end = instant_value(bounds[1]) if bounds and bounds[1] else None
        at = instant_value(point.isoformat()) if point is not None else None
        matches = [item for item in self._temporal_revisions(doc['_source'])
                   if item['revision'] == revision]
        if (len(matches) != 1 or not self._temporal_eligible(matches[0], at, start, end)
                or hashlib.sha256(matches[0]['content'].encode('utf-8')).hexdigest() != content_sha256):
            return None
        return {key: matches[0][key] for key in ('content', 'source', 'category', 'updated_at')}

    @staticmethod
    def _historical_lexical_fields(interval, revision):
        first, last = (instant_value(interval.get(key)) for key in ('valid_from', 'valid_to'))
        # Empty intervals remain retained for audit but must not enter discovery.
        if first is None or last is None or first >= last:
            first = last = None
        return {'content': revision['content'], 'is_canary': revision['source'] == 'canary',
                'start_us': first, 'end_us': last}

    @classmethod
    def _valid_historical_lexical(cls, item, revision):
        return (type(item['is_canary']) is bool
                and all(item[key] is None or type(item[key]) is int for key in ('start_us', 'end_us'))
                and all(item[key] == value for key, value in cls._historical_lexical_fields(item, revision).items()))

    def _search_temporal(self, query, limit, point, bounds, *, prefetch=False):
        """Search indexed vectors for retained revisions; current CAS state is authoritative."""
        self.verify()
        vector = self._vector(query)
        filters: list[dict] = [*self._active_filters(include_revision_deleted=True), *self._conflict_filters()]
        if prefetch:
            # Correction and the supported SQLite import preserve category
            # across the chain. Check the exact revision again at readback.
            filters.append({'terms': {'category': sorted(_PREFETCH_CATEGORIES)}})
        size = min(24, limit * 3)
        semantic = self._hits({'bool': {'should': [
            {'knn': {'vector': {'vector': vector, 'k': size,
                                'filter': {'bool': {'filter': filters}}}}},
            {'nested': {'path': 'temporal_history', 'query': {'knn': {'temporal_history.vector': {
                'vector': vector, 'k': size, 'filter': {'bool': {'filter': filters}}}}}}}],
            'minimum_should_match': 1}}, size)
        lexical = self._hits({'bool': {'filter': filters, 'must': [{'match': {'content': {
            'query': query, 'minimum_should_match': '2<65%'}}}]}}, size)
        candidates = dict(semantic)
        candidates.update(lexical)
        start_bound = instant_value(bounds[0]) if bounds and bounds[0] else None
        end_bound = instant_value(bounds[1]) if bounds and bounds[1] else None
        point_bound = instant_value(point.isoformat()) if point is not None else None
        if self._historical_lexical:
            window: list[dict] = [{'exists': {'field': 'temporal_history.start_us'}},
                                  {'term': {'temporal_history.is_canary': False}}]
            if point_bound is not None:
                window.append({'range': {'temporal_history.start_us': {'lte': point_bound}}})
                window.append({'range': {'temporal_history.end_us': {'gt': point_bound}}})
            else:
                if start_bound is not None:
                    window.append({'range': {'temporal_history.end_us': {'gt': start_bound}}})
                if end_bound is not None:
                    window.append({'range': {'temporal_history.start_us': {'lt': end_bound}}})
            historical_lexical = self._hits({'bool': {'filter': filters, 'must': [{'nested': {
                'path': 'temporal_history', 'query': {'bool': {'filter': window, 'must': [
                    {'match_phrase': {'temporal_history.content': query}},
                ]}},
            }}]}}, size)
            candidates.update(historical_lexical)
        ids = list(candidates)
        docs = self._recall_docs(ids, include_history=True)
        rows = []
        observed_at = _now()
        for ident, doc in zip(ids, docs, strict=True):
            row = doc.get('_source', {}) if isinstance(doc, dict) else {}
            state = row.get('state')
            if (not self._current(doc, ident, active_only=(state != 'revision_deleted'))
                    or self._record_expired(row, now=observed_at)):
                continue
            if candidates[ident][1:] != (doc['_seq_no'], doc['_primary_term']):
                continue
            for revision in self._temporal_revisions(row):
                if (not self._not_expired(row, now=observed_at, revision=revision['revision'])
                        or not self._temporal_eligible(revision, point_bound, start_bound, end_bound)
                        or row.get('conflict_status') in _CONFLICT_BLOCKED
                        or (prefetch and revision['category'] not in _PREFETCH_CATEGORIES)):
                    continue
                if not query_support_decision(query, [revision['content']], ordinary=True).supported:
                    continue
                try:
                    stored = unit_vector(revision['vector'], self.backend.dimension)
                except ValueError:
                    continue
                cosine = sum(a * b for a, b in zip(vector, stored, strict=True))
                method = 'opensearch-temporal-revision-vector-v1'
                if cosine < _MIN_COSINE:
                    # A candidate is already bounded, fresh and fully supported.
                    # Match only the selected revision, never its current tip.
                    if not phrase_match(query, revision['content']):
                        continue
                    method = 'opensearch-temporal-revision-phrase-v1'
                rows.append({'id': ident, **{key: row[key] for key in ('namespace', 'workspace')},
                    'revision': revision['revision'], 'updated_at': revision['updated_at'],
                    'content': revision['content'], 'source': revision['source'],
                    'category': revision['category'], 'entities': [e.casefold() for e in extract_entities(revision['content'])],
                    'status': 'active', 'embedding_score': round(cosine, 8), 'score': round(max(0., cosine), 8),
                    'retrieval_method': method,
                    # State the retained interval that admitted this revision;
                    # a caller cannot otherwise reproduce the selection rule.
                    't_valid': revision.get('valid_from'), 't_invalid': revision.get('valid_to'),
                    **({'temporal_filter': {
                        'overlap_start': bounds[0], 'overlap_end': bounds[1],
                        'bounds': '[start,end)',
                        # Temporal rows cite the fact itself, not graph evidence.
                        'evidence_policy': 'independent_fact'}} if bounds is not None else {})})
        self.verify()
        return sorted(rows, key=lambda item: (-item['score'], item['id'], -item['revision']))[:limit]

    def _recall_docs(self, ids, *, include_history=False):
        if not ids:
            return []
        excludes = '' if include_history else '&_source_excludes=history,temporal_history,correction_events'
        response = self.backend._request('POST', '/_mget?realtime=true' + excludes, {'ids': ids})
        docs = response.get('docs') if isinstance(response, dict) else None
        if (not isinstance(docs, list) or any(not isinstance(d, dict) or 'error' in d for d in docs)
                or [d.get('_id') for d in docs] != ids):
            raise RuntimeError('OpenSearch recall readback was incomplete')
        # A record may disappear after candidate enumeration. Only a genuine,
        # bodyless miss from the expected index can be dropped without error.
        for doc in docs:
            found = doc.get('found')
            if (doc.get('_index') != self._served_index or type(found) is not bool
                    or (not found and ('_source' in doc or 'fields' in doc))
                    or (found and not isinstance(doc.get('_source'), dict))):
                raise RuntimeError('invalid OpenSearch recall readback')
        return docs

    def _search_chunk(self, query, limit, *, prefetch=False, channel_cap=24, literal=False):
        self.verify()
        vector = self._vector(query)
        entities = {e.casefold() for e in extract_entities(query)}
        support = LiteralQuerySupport(query) if literal else None
        filters: list[dict] = [*self._active_filters(),
                               {'bool': {'must_not': [{'term': {'source': 'canary'}}]}},
                               *self._conflict_filters()]
        # Keep both endpoints of the current indexed millisecond bucket. The
        # exact half-open validity check belongs to realtime readback.
        bucket = aware_timestamp(_now(), 'observed_at').isoformat(timespec='milliseconds')
        filters.extend([{'range': {'valid_from': {'lte': bucket}}}, {'bool': {'should': [
            {'bool': {'must_not': [{'exists': {'field': 'valid_to'}}]}},
            {'range': {'valid_to': {'gte': bucket}}},
        ], 'minimum_should_match': 1}}])
        if prefetch:
            filters.append({'terms': {'category': sorted(_PREFETCH_CATEGORIES)}})
        size = min(channel_cap, limit * 3)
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
        # The wider literal channel union can contain large embedding vectors.
        # Keep its individual realtime responses bounded without changing the
        # ordinary hybrid path or the observation time for eligibility.
        docs = (self._recall_docs(ids) if channel_cap == 24 else
                [doc for start in range(0, len(ids), 24) for doc in self._recall_docs(ids[start:start + 24])])
        observed = _now()
        for ident, doc in zip(ids, docs, strict=True):
            if not self._current_hybrid_eligible(doc, ident, prefetch=prefetch, observed=observed):
                continue
            version = (doc['_seq_no'], doc['_primary_term'])
            ranks = [table[ident][0] if ident in table and table[ident][1:] == version else None
                     for table in (lexical, semantic, entity)]
            if all(r is None for r in ranks):
                continue
            row = doc['_source']
            decision = (support.decision(query, [row['content']]) if support is not None
                        else query_support_decision(query, [row['content']], ordinary=True))
            if not decision.supported:
                continue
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
