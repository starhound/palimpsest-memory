"""Process-scoped isolation for bounded synthetic evaluations; no remote providers.

Environment/socket patches are not safe for concurrent evaluators in one process.
Worker threads may run inside one context; independent runs use separate processes.
"""
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest import vector_invalidation
from palimpsest.vector_identity import identity
from palimpsest.vector_store import SQLiteVectorStore

ACTOR = Identity('evaluation-owner', 'synthetic', 'evaluation-fixture')
OTHER = Identity('evaluation-other', 'synthetic', 'evaluation-fixture')


def _blocked(*args, **kwargs):
    raise RuntimeError('network forbidden in offline evaluation')


@contextmanager
def isolated_environment():
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(('PALIMPSEST_', 'REMOTE_GPU_', 'LANGFUSE_'))}
    clean.update(PALIMPSEST_EMBEDDING_ENABLED='0', PALIMPSEST_MEMORY_BACKEND='deterministic',
                 PALIMPSEST_LANGFUSE_ENABLED='0', LANGFUSE_ENABLED='0')
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, clean, clear=True))
        for target in ('socket.create_connection', 'socket.socket.connect', 'socket.socket.connect_ex'):
            stack.enter_context(patch(target, _blocked))
        yield


@contextmanager
def fixture_service():
    with tempfile.TemporaryDirectory(prefix='palimpsest-evaluation-') as directory:
        store = Store(Path(directory) / 'synthetic.sqlite3', namespace='evaluation/finish-v1',
                      workspace=ACTOR.workspace,
                      freshness_policy={'version': 'evaluation-no-age-policy-v1', 'rules': []})
        service = Service(store, require_principal=True, tracer=SimpleNamespace(enabled=False))
        backend = SQLiteVectorStore(str(Path(directory) / 'vectors.sqlite3'))
        service.research.vector_store = backend
        try:
            yield service
        finally:
            backend.close()


def remember(service, content, **kwargs):
    row = service.dispatch('remember', dict(content=content, source='evaluation:synthetic',
                                           t_valid='2026-01-01T00:00:00Z', **kwargs), principal=ACTOR)
    # Intentional forbidden-category controls must remain blocked; they are not
    # positive vector fixtures and must never receive a bootstrap vector.
    if row['category'] in {'secret', 'prompt_injection', 'do_not_remember', 'deleted', 'query_negative'}:
        repair = service.dispatch('provenance_repair', {'id': row['id'], 'user_confirmed': True},
                                  principal=ACTOR)
        if repair['repair_applied'] or not repair['reason_code'].startswith('repair_blocked_'):
            raise ValueError('synthetic forbidden-category repair unexpectedly admitted')
        return row
    # Establish a real first destination before repair invalidates it. Unknown
    # historical obligations must never be cleared or inferred away by setup.
    backend = service.research.vector_store
    target = backend.retention_identity()
    if not target or backend.get(row['id']) is not None:
        raise ValueError('synthetic first destination unavailable')
    with service.store.transaction() as db:
        if db.execute('SELECT 1 FROM forget_cleanup_jobs WHERE fact_id=?', (row['id'],)).fetchone():
            raise ValueError('synthetic fixture already has cleanup history')
        vector_invalidation.enqueue(service.store, db, row['id'], target)
    backend.upsert(row['id'], [1., 0.], identity(row, 'synthetic-bootstrap-v1', 2))
    repair = service.dispatch('provenance_repair', {'id': row['id'], 'user_confirmed': True,
                     'source_ref': 'evaluation:synthetic', 'source_hash': 'fixture-hash-v1'}, principal=ACTOR)
    if not repair['repair_applied'] or repair['classification'] != 'verified':
        raise ValueError('synthetic provenance repair incomplete')
    if service.research.forget_cleanup_process(principal=ACTOR)['pending']:
        raise ValueError('synthetic repair cleanup incomplete')
    return row
