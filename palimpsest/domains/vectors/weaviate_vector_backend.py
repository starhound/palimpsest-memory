"""Native Weaviate REST candidate index; never an authority for memory facts."""
from __future__ import annotations

import json
import math
import re
import uuid
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request

from .vector_adapters import RemoteVectorAdapter, RemoteVectorMatch, urlopen
from .vector_identity import unit_vector, validate_record

_MAX_BYTES = 8 * 1024 * 1024
_NAMESPACE = uuid.UUID('237aa318-7d79-5291-85c3-80821018872f')
_SPACE_FIELDS = ('model_id', 'dimension', 'namespace', 'workspace', 'generation_policy')


def _compatible_space(existing, requested):
    """Overwrites may replace content revisions, never another vector space."""
    return all(existing.get(field) == requested.get(field) for field in _SPACE_FIELDS)


# Successful replies are validated per method; a success code that is wrong
# for the method is a transport fault, not an acknowledgement.
_SUCCESS_STATUSES = {'GET': (200,), 'POST': (200, 201), 'PUT': (200,), 'DELETE': (204,)}


class WeaviateVectorBackend(RemoteVectorAdapter):
    """Single-tenant, unnamed user-supplied vectors in a cosine class.

    Construction performs no I/O. Call initialize explicitly for a new class,
    or inspect to check an existing class before use. No automatic migration,
    backfill, retention identity or deletion certificate is provided.
    """

    backend = 'weaviate'

    def __init__(self, base_url, *, class_name='PalimpsestVector', api_key=None,
                 timeout=10.0, allow_remote=False, dimension=None):
        try:
            super().__init__(base_url, api_key=api_key, timeout=timeout,
                             allow_remote=allow_remote)
            if (not isinstance(class_name, str)
                    or not re.fullmatch(r'[A-Z][A-Za-z0-9_]{0,127}', class_name)
                    or (api_key is not None and (not api_key or len(api_key) > 8192
                        or any(ord(c) < 33 or ord(c) > 126 for c in api_key)))):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ValueError('invalid Weaviate configuration') from None
        if dimension is not None and (type(dimension) is not int or dimension < 1):
            raise ValueError('invalid Weaviate dimension')
        self.dimension = dimension
        self.class_name = class_name

    def object_id(self, key):
        if (not isinstance(key, str) or not key or len(key) > 512
                or any(ord(c) < 32 or ord(c) == 127 for c in key)):
            raise ValueError('invalid Weaviate key')
        try:
            return str(uuid.uuid5(_NAMESPACE, self.class_name + '\0' + key))
        except (UnicodeError, ValueError):
            raise ValueError('invalid Weaviate key') from None

    def _request(self, method, path, payload=None, *, missing=False):
        try:
            data = None if payload is None else json.dumps(payload, allow_nan=False).encode()
            if data is not None and len(data) > _MAX_BYTES:
                raise ValueError('request exceeded byte limit')
            headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
            if self.api_key:
                headers['Authorization'] = 'Bearer ' + self.api_key
            request = Request(self.base_url + '/v1' + path, data=data,
                              headers=headers, method=method)
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read(_MAX_BYTES + 1)
                if len(raw) > _MAX_BYTES:
                    raise ValueError
                if response.status not in _SUCCESS_STATUSES.get(method, ()):
                    raise RuntimeError('Weaviate request failed')
                if response.status == 204:
                    return None
                document = json.loads(raw)
                if not isinstance(document, dict):
                    raise ValueError
                return document
        except HTTPError as exc:
            status = exc.code
            exc.close()  # Never read or propagate vendor error bodies.
            if missing and status == 404:
                return None
            raise RuntimeError('Weaviate request failed') from None
        except (OSError, ValueError, TypeError, OverflowError, HTTPException):
            raise RuntimeError('Weaviate request failed') from None

    def _path(self, key):
        return '/objects/' + self.class_name + '/' + self.object_id(key)

    def _record(self, vector, metadata):
        try:
            values = list(validate_record(vector, metadata))
            if self.dimension is not None and len(values) != self.dimension:
                raise ValueError('vector dimension mismatch')
            json.dumps(metadata, allow_nan=False)
            return values
        except (TypeError, ValueError, OverflowError, UnicodeError):
            raise ValueError('invalid Weaviate record') from None

    def _decode(self, obj, key=None, *, graphql=False, dimension=None):
        try:
            props = obj if graphql else obj['properties']
            original = props['palimpsest_key']
            additional = obj['_additional'] if graphql else obj
            if (key is not None and original != key
                    or additional['id'] != self.object_id(original)
                    or (not graphql and obj['class'] != self.class_name)):
                raise ValueError
            metadata = json.loads(props['palimpsest_metadata'])
            raw_vector = additional['vector']
            values = self._record(raw_vector, metadata)
            if 'generation_policy' in metadata and not math.isclose(math.hypot(*raw_vector), 1., rel_tol=1e-6, abs_tol=1e-6):
                raise ValueError('nonunit stored vector')
            if dimension is not None and len(values) != dimension:
                raise ValueError
            return original, values, metadata
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
            raise ValueError('malformed Weaviate response') from None

    def get(self, key):
        document = self._request('GET', self._path(key) + '?include=vector', missing=True)
        if document is None:
            return None
        _, values, metadata = self._decode(document, key)
        return values, metadata

    def upsert(self, key, vector, metadata=None):
        metadata = {} if metadata is None else metadata
        values = self._record(vector, metadata)
        path = self._path(key)
        payload = {'class': self.class_name, 'id': self.object_id(key),
                   'vector': values, 'properties': {'palimpsest_key': key,
                   'palimpsest_metadata': json.dumps(metadata, allow_nan=False)}}
        # GET validates binding before replacing. A create race is surfaced,
        # never blindly retried as an overwrite of an unverified object.
        # An overwrite may replace a content revision, but never silently
        # move the object into a different model or scope space.
        existing = self.get(key)
        if existing is not None and not _compatible_space(existing[1], metadata):
            raise ValueError('incompatible Weaviate vector space')
        result = self._request('PUT' if existing is not None else 'POST',
                               path if existing is not None else '/objects', payload)
        # Acknowledgement requires the stored vector and metadata to match the
        # request, not merely a well-bound object for the right key.
        _, stored_values, stored_metadata = self._decode(result, key)
        if (len(stored_values) != len(values)
                or any(not math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-8)
                       for a, b in zip(stored_values, values))
                or stored_metadata != metadata):
            raise RuntimeError('Weaviate write verification failed')

    def delete(self, key):
        self._request('DELETE', self._path(key), missing=True)

    def search(self, vector, limit=10):
        try:
            values = list(unit_vector(vector, self.dimension))
        except (ValueError, TypeError, OverflowError):
            raise ValueError('invalid Weaviate record') from None
        if type(limit) is not int or limit > 1000:
            raise ValueError('invalid Weaviate limit')
        if limit < 1:
            return []
        query = ('{Get{' + self.class_name + '(nearVector: {vector: '
                 + json.dumps(values) + '}, limit: ' + str(limit)
                 + '){palimpsest_key palimpsest_metadata _additional{id vector distance}}}}')
        document = self._request('POST', '/graphql', {'query': query})
        try:
            if document.get('errors'):
                raise ValueError
            rows = document['data']['Get'][self.class_name]
            if not isinstance(rows, list) or len(rows) > limit:
                raise ValueError
            matches, seen = [], set()
            for row in rows:
                key, _, metadata = self._decode(row, graphql=True, dimension=len(values))
                distance = row['_additional']['distance']
                if (key in seen or type(distance) not in (int, float)
                        or not math.isfinite(distance) or not 0 <= distance <= 2):
                    raise ValueError
                seen.add(key)
                matches.append(RemoteVectorMatch(key, 1.0 - distance, metadata))
            return sorted(matches, key=lambda match: (-match.score, match.key))
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise ValueError('malformed Weaviate response') from None

    def inspect(self):
        """GET-only shared readiness report; no endpoint, parity or erasure claim."""
        result = {'backend': self.backend, 'dimension': self.dimension,
                  'ready': False, 'reason': 'backend_unavailable',
                  'authoritative': False, 'retention_proof': False}
        try:
            schema = self._request('GET', '/schema/' + self.class_name, missing=True)
            if schema is None:
                result['reason'] = 'index_missing'
                return result
            properties = {}
            for prop in schema['properties']:
                if prop['name'] in properties:
                    # Duplicate property names are a vendor schema fault; a
                    # mapping must never be validated by last-wins behavior.
                    raise ValueError
                properties[prop['name']] = prop['dataType']
            ready = (schema['class'] == self.class_name and schema['vectorizer'] == 'none'
                     and schema['vectorIndexConfig']['distance'] == 'cosine'
                     and not schema.get('vectorConfig')
                     and not schema.get('multiTenancyConfig', {}).get('enabled', False)
                     and properties.get('palimpsest_key') == ['text']
                     and properties.get('palimpsest_metadata') == ['text'])
            result.update(ready=ready, reason='ready' if ready else 'mapping_mismatch')
        except (KeyError, TypeError, AttributeError, ValueError):
            result['reason'] = 'mapping_mismatch'
        except RuntimeError:
            pass
        return result

    def initialize(self):
        """Explicitly create a missing class; refuse incompatible existing schemas."""
        schema = self._request('GET', '/schema/' + self.class_name, missing=True)
        if schema is None:
            self._request('POST', '/schema', {
                'class': self.class_name, 'vectorizer': 'none',
                'vectorIndexConfig': {'distance': 'cosine'},
                'properties': [{'name': 'palimpsest_key', 'dataType': ['text']},
                               {'name': 'palimpsest_metadata', 'dataType': ['text']}]})
        if not self.inspect()['ready']:
            raise ValueError('incompatible Weaviate schema')

    def close(self):
        """No persistent connections are owned by this backend."""
