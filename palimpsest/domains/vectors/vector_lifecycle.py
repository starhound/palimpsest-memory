"""Explicit lifecycle capabilities, not structural/duck-typed backend trust.

Only these exact native implementations may discharge durable obligations.
Remote proof covers the active concrete index, never backups or snapshots.

OpenSearch UUID checks are observational, not an atomic UUID-conditioned REST
write. Operators must prohibit concurrent index/alias administration and writers
outside this Store. An index replacement between check and request can receive
a write before the post-check refuses acknowledgement. In-flight writes carry
a durable marker in the existing write_generation column: timeout/crash or a
post-write race leaves a manual reconciliation hold, never an automatic retry
or cleanup certification. No API here claims to reconcile those holds.
"""
from abc import ABC, abstractmethod


class VectorLifecycle(ABC):
    remote = False

    def __init__(self, backend):
        self.backend = backend

    @abstractmethod
    def identity(self):
        """Return a verified destination identity, or None (fail closed)."""

    @abstractmethod
    def delete(self, key, target_id):
        """Return True only after durable acknowledgement and readback."""

    def transaction_active(self):
        return False

    def upsert(self, key, vector, metadata, target_id):
        self.backend.upsert(key, vector, metadata)


class SQLiteLifecycle(VectorLifecycle):
    def identity(self):
        return self.backend.retention_identity()

    def transaction_active(self):
        return self.backend._atomic or self.backend.db.in_transaction

    def delete(self, key, target_id):
        return self.backend.retention_delete(key, target_id)


class OpenSearchLifecycle(VectorLifecycle):
    remote = True

    def identity(self):
        return self.backend._lifecycle_identity()

    def delete(self, key, target_id):
        return self.backend._lifecycle_delete(key, target_id)

    def upsert(self, key, vector, metadata, target_id):
        self.backend._lifecycle_upsert(key, vector, metadata, target_id)


def lifecycle_for(backend):
    from .vector_store import SQLiteVectorStore
    from .native_search_backends import NativeOpenSearchVectorStore
    if type(backend) is SQLiteVectorStore:
        return SQLiteLifecycle(backend)
    if type(backend) is NativeOpenSearchVectorStore:
        return OpenSearchLifecycle(backend)
    return None
