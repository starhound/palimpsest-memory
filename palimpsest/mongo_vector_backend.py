"""Optional PyMongo derived vector index; SQLite remains authoritative.

No initialization, backfill, or network access occurs at construction. Injected
Collections are caller-owned; URI clients are created lazily with connect=False.
"""
from __future__ import annotations

import json
import math
from urllib.parse import urlsplit
from ipaddress import ip_address

from .vector_identity import unit_vector, validate_record
from .vector_store import VectorMatch


def _name(value):
    if (not isinstance(value, str) or not value or len(value) > 120
            or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in value)):
        raise ValueError('invalid MongoDB name')
    return value


def _key(value):
    if (not isinstance(value, str) or not value or len(value) > 512
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError('invalid MongoDB document key')
    return value


_MAX_RECORD_BYTES = 16 * 1024 * 1024  # MongoDB refuses documents larger than 16 MiB.


def _record_bytes(record):
    """Deterministic encoded record size computed without a driver."""
    return len(json.dumps(record, separators=(',', ':'), ensure_ascii=False,
                          allow_nan=False).encode('utf-8'))


def _strict_json(value):
    """Recursively accept only faithful JSON documents (BSON-subset safe)."""
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_strict_json(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _strict_json(item)
                   for key, item in value.items())
    return False


def _uri_policy(uri, allow_remote):
    """Validate seed addresses without importing a driver or resolving DNS."""
    try:
        parsed = urlsplit(uri)
        if parsed.scheme not in {'mongodb', 'mongodb+srv'} or parsed.fragment:
            raise ValueError
        seeds = parsed.netloc.rsplit('@', 1)[-1].split(',')
        if not seeds or not all(seeds):
            raise ValueError
        for seed in seeds:
            target = urlsplit('mongodb://' + seed)
            host = target.hostname
            port = target.port
            if not host or '%' in host or (port is not None and not 1 <= port <= 65535):
                raise ValueError
            if parsed.scheme == 'mongodb+srv' and (len(seeds) != 1 or port is not None):
                raise ValueError
            try:
                local = ip_address(host).is_loopback
            except ValueError:
                local = host.lower() == 'localhost'
            if not allow_remote and (not local or parsed.scheme == 'mongodb+srv'):
                raise ValueError
    except (TypeError, ValueError):
        raise ValueError('invalid or nonlocal MongoDB connection configuration') from None


class _DriverUnavailable(RuntimeError):
    """Fixed optional-dependency diagnostic, distinct from driver exceptions."""


class MongoVectorStore:
    """Native Collection CRUD with an optional, lazy official-driver route."""

    backend = 'mongodb'

    def __init__(self, dimension, *, collection=None, uri=None, database=None,
                 collection_name=None, index='palimpsest_vector', timeout=10.0, allow_remote=False):
        if type(dimension) is not int or dimension < 1:
            raise ValueError('dimension must be a positive integer')
        self.dimension = dimension
        if type(allow_remote) is not bool: raise ValueError("allow_remote must be boolean")
        self.allow_remote = allow_remote
        self.index = _name(index)
        self._injected = collection
        self._client = None
        self._uri = uri
        self._database = database
        self._collection_name = collection_name
        try:
            if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 300:
                raise ValueError
            self.timeout = float(timeout)
        except Exception:
            raise ValueError('invalid MongoDB timeout') from None
        if collection is not None:
            if uri is not None or database is not None or collection_name is not None:
                raise ValueError('choose Collection injection or URI configuration')
        else:
            if (not isinstance(uri, str) or not uri.startswith(('mongodb://', 'mongodb+srv://'))
                    or any(ord(c) < 33 or ord(c) == 127 for c in uri)):
                raise ValueError('invalid MongoDB connection configuration')
            _uri_policy(uri, allow_remote)
            _name(database)
            _name(collection_name)

    def _collection(self):
        if self._injected is not None:
            return self._injected
        if self._client is None:
            try:
                from pymongo import MongoClient
            except ImportError:
                raise _DriverUnavailable('optional pymongo driver is required') from None
            try:
                options = {} if self.allow_remote else {"directConnection": True}
                self._client = MongoClient(self._uri, connect=False, **options,
                    serverSelectionTimeoutMS=self._timeout_ms,
                    connectTimeoutMS=self._timeout_ms, socketTimeoutMS=self._timeout_ms,
                    timeoutMS=self._timeout_ms)
            except Exception:
                raise RuntimeError('MongoDB client configuration failed') from None
        return self._client[self._database][self._collection_name]

    def _call(self, action):
        # Resolve outside the operation boundary to preserve the fixed optional-driver diagnostic.
        try:
            collection = self._collection()
        except _DriverUnavailable:
            raise
        except Exception:
            raise RuntimeError('MongoDB client configuration failed') from None
        try:
            return action(collection)
        except Exception:
            raise RuntimeError('MongoDB vector operation failed') from None

    def _validated(self, vector, metadata, *, reading=False):
        try:
            if not isinstance(metadata, dict) or not _strict_json(metadata):
                raise ValueError
            if 'dimension' in metadata and (type(metadata['dimension']) is not int
                                            or metadata['dimension'] != self.dimension):
                raise ValueError
            values = list(validate_record(vector, {**metadata, 'dimension': self.dimension}))
            if (reading and 'generation_policy' in metadata
                    and not math.isclose(math.hypot(*vector), 1.0, rel_tol=1e-6, abs_tol=1e-6)):
                raise ValueError
            return values
        except Exception:
            raise ValueError('invalid MongoDB vector record') from None

    def upsert(self, key, vector, metadata=None):
        key = _key(key)
        metadata = {} if metadata is None else metadata
        values = self._validated(vector, metadata)
        record = {'_id': key, 'vector': values, 'metadata': metadata}
        if _record_bytes(record) > _MAX_RECORD_BYTES:
            raise ValueError('MongoDB record exceeds byte limit')
        result = self._call(lambda c: c.replace_one({'_id': key}, record, upsert=True))
        if getattr(result, 'acknowledged', False) is not True:
            raise RuntimeError('MongoDB write not acknowledged')

    def get(self, key):
        key = _key(key)
        row = self._call(lambda c: c.find_one({'_id': key}))
        if row is None:
            return None
        try:
            if not isinstance(row, dict) or row['_id'] != key:
                raise ValueError
            metadata = row['metadata']
            values = self._validated(row['vector'], metadata, reading=True)
            if _record_bytes({'_id': key, 'vector': values,
                              'metadata': metadata}) > _MAX_RECORD_BYTES:
                raise ValueError
            return values, metadata
        except Exception:
            raise ValueError('invalid MongoDB vector record') from None

    def delete(self, key):
        key = _key(key)
        result = self._call(lambda c: c.delete_one({'_id': key}))
        if getattr(result, 'acknowledged', False) is not True:
            raise RuntimeError('MongoDB write not acknowledged')

    def close(self):
        if self._client is not None:
            client, self._client = self._client, None
            try:
                client.close()
            except Exception:
                raise RuntimeError('MongoDB client close failed') from None

    def search(self, vector, limit=10):
        try:
            values = list(unit_vector(vector, self.dimension))
        except Exception:
            raise ValueError('invalid MongoDB query vector') from None
        if type(limit) is not int or limit > 1000:
            raise ValueError('limit must be an integer at most 1000')
        if limit < 1:
            return []
        pipeline = [
            {'$vectorSearch': {'index': self.index, 'path': 'vector',
                'queryVector': values, 'numCandidates': min(10000, limit * 20), 'limit': limit}},
            {'$limit': limit},
            {'$project': {'_id': 1, 'vector': 1, 'metadata': 1,
                          'score': {'$meta': 'vectorSearchScore'}}}]

        def fetch(collection):
            cursor = collection.aggregate(pipeline, maxTimeMS=self._timeout_ms,
                                          batchSize=limit)
            try:
                rows = []
                for row in cursor:
                    rows.append(row)
                    if len(rows) > limit:
                        raise ValueError
                return rows
            finally:
                close = getattr(cursor, 'close', None)
                if close is not None:
                    close()

        rows = self._call(fetch)
        matches, seen = [], set()
        try:
            for row in rows:
                key = _key(row['_id'])
                score = row['score']
                if (key in seen or type(score) not in (int, float)
                        or not math.isfinite(score) or not 0 <= score <= 1):
                    raise ValueError
                values = self._validated(row['vector'], row['metadata'], reading=True)
                if _record_bytes({'_id': key, 'vector': values,
                                  'metadata': row['metadata']}) > _MAX_RECORD_BYTES:
                    raise ValueError
                seen.add(key)
                matches.append(VectorMatch(key, 2.0 * score - 1.0, row['metadata']))
        except Exception:
            raise ValueError('invalid MongoDB vector matches') from None
        return sorted(matches, key=lambda match: (-match.score, match.key))

    @property
    def _timeout_ms(self):
        return max(1, int(self.timeout * 1000))

    def inspect(self):
        """Read-only index inspection, not data parity or erasure evidence."""
        result = {'backend': self.backend, 'dimension': self.dimension,
                  'ready': False, 'reason': 'backend_unavailable',
                  'authoritative': False, 'retention_proof': False}

        def fetch(collection):
            cursor = collection.list_search_indexes(name=self.index)
            try:
                # Named inspection should return at most one index.
                rows = []
                for row in cursor:
                    rows.append(row)
                    if len(rows) > 1:
                        raise ValueError
                return rows
            finally:
                close = getattr(cursor, 'close', None)
                if close is not None:
                    close()

        try:
            rows = self._call(fetch)
            if not rows:
                result['reason'] = 'index_missing'
                return result
            row = rows[0]
            expected = {'fields': [{'type': 'vector', 'path': 'vector',
                        'numDimensions': self.dimension, 'similarity': 'cosine'}]}
            if (row.get('name') != self.index or row.get('type') != 'vectorSearch'
                    or row.get('latestDefinition') != expected):
                result['reason'] = 'index_mismatch'
            elif row.get('status') != 'READY' or row.get('queryable') is not True:
                result['reason'] = 'index_not_ready'
            else:
                result.update(ready=True, reason='ready')
        except Exception:
            pass
        return result
