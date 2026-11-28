"""Numerical test doubles only. These do not approximate semantic embeddings."""
from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.vector_identity import validate_record


class NumericFixtureProvider:
    model_id = 'synthetic-numeric-v1'
    dimension = 2

    def __init__(self, mode='vector-fixture'):
        if mode not in {'vector-fixture', 'outage'}:
            raise ValueError('invalid fixture provider mode')
        self.mode = mode
        self.calls = 0
        self.failures = 0

    def embed(self, texts):
        self.calls += 1
        if self.mode == 'outage':
            self.failures += 1
            raise RuntimeError('synthetic provider outage')
        # Opposite query vector explicitly exercises the no-positive-signal path.
        vectors = tuple((-1.0, 0.0) if text == 'Cedar archive owner'
                        else (1.0, 0.0) if 'Mira' in text or text.endswith('owner')
                        else (0.0, 1.0) for text in texts)
        return EmbeddingBatch(self.model_id, self.dimension, vectors, provider='synthetic-fixture')


class FixtureVectorStore:
    """Read-only measurement snapshot of explicitly materialized fixture vectors.

    Setup writes finish before load workers share read-only records. The real
    reranker validates each record against the current source revision/scope.
    """
    def __init__(self):
        self.records = {}

    def upsert(self, memory_id, vector, metadata):
        self.records[memory_id] = (validate_record(vector, metadata), dict(metadata))

    def get(self, memory_id):
        return self.records.get(memory_id)


def materialize_fixture_vectors(service, expected, principal):
    """Explicitly enrich this disposable fixture after provenance repair.

    Never clear invalidation jobs or manufacture revision metadata: use the
    production materializer, which writes identity and completes durable intent.
    This setup is excluded from measured retrieval and outage injection.
    """
    service.research.vector_provider = NumericFixtureProvider()
    result = service.research.embed_current_memories(limit=expected, principal=principal)
    if result['embedded'] != expected:
        raise ValueError('synthetic vector materialization incomplete')
    # The real tracked SQLite destination retains its durable identity/history.
    # Workers share only this immutable in-memory snapshot, not a thread-bound
    # SQLite connection. Snapshot records still undergo real revision checks.
    snapshot = FixtureVectorStore()
    with service.store._connection() as db:
        rows = db.execute('SELECT id FROM memories WHERE namespace=? AND workspace=?',
                          (service.store.namespace, service.store.workspace)).fetchall()
    for row in rows:
        record = service.research.vector_store.get(row['id'])
        if record is not None:
            snapshot.upsert(row['id'], *record)
    if len(snapshot.records) != expected:
        raise ValueError('synthetic vector snapshot incomplete')
    return snapshot
