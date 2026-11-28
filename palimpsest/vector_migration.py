"""Explicit local operator migration. Never invoked by reads or configuration.

SQLite's vector transaction is the activation boundary. The source Store writer
lock is held only for final validation/writes, never across provider requests.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from functools import wraps
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid

from .retrieval import support_decision
from .recovery_migration import source_identity, vector_checkpoint
from .store import Store
from .vector_identity import GENERATION_POLICY, batch_vectors, compatible, identity
from .vector_store import SQLiteVectorStore

POLICY = 'sqlite-vector-migration-v2'
JOURNAL = 'palimpsest_vector_migrations'
HEADS = 'palimpsest_vector_heads'
MAX_ROWS = 10000


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


class MigrationInvalidated(ValueError):
    """A reviewed snapshot can no longer be used, even if later restored."""


def invalidates_snapshot(method):
    @wraps(method)
    def run(self, generation, *args, **kwargs):
        try:
            return method(self, generation, *args, **kwargs)
        except MigrationInvalidated:
            # The failed batch/activation transaction has already rolled back.
            # Persist refusal separately, without touching the active table.
            with self.backend.transaction():
                journal = self._load(generation)
                if journal['state'] in ('staging', 'verified'):
                    self.backend.db.execute(f'DROP TABLE IF EXISTS pm_stage_{generation}')
                    self.backend.db.execute(f'UPDATE {JOURNAL} SET state=?,previous=? WHERE id=?',
                                            ('invalidated', '{}', generation))
            raise
    return run


class VectorMigration:
    """Trusted local/OS-authorized API, exact Store scope only (not global union).

    Remote/native adapters lack transactional generations and are rejected before
    provider calls. No provider or retrieval configuration is ever changed.
    """
    def __init__(self, store, backend, *, trusted_local=False):
        if trusted_local is not True:
            raise PermissionError('migration requires trusted local operator authorization')
        if type(store) is not Store:
            raise ValueError('migration requires the authoritative local SQLite Store')
        if type(backend) is not SQLiteVectorStore:
            raise ValueError('atomic migration/rollback supports local SQLiteVectorStore only')
        self.store, self.backend = store, backend
        files = backend.db.execute('PRAGMA database_list').fetchall()
        self.vector_path = str(Path(files[0][2]).resolve()) if files[0][2] else ''
        self.source_path = str(Path(store._path).resolve())
        if (not self.vector_path or self.vector_path == self.source_path
                or Path(self.vector_path).samefile(self.source_path)):
            raise ValueError('migration requires separate file-backed source and vector databases')
        if (backend.db.execute('PRAGMA journal_mode').fetchone()[0] in ('off', 'memory')
                or backend.db.execute('PRAGMA synchronous').fetchone()[0] == 0):
            raise ValueError('migration requires SQLite crash-recovery journaling and synchronous writes')
        if backend.table.startswith('pm_stage_') or backend.table in (JOURNAL, HEADS):
            raise ValueError('reserved migration table')
        with store._connection() as db:
            source_identity(db)
        self._checkpoint()

    def _checkpoint(self):
        # All statements must observe one SQLite checkpoint, including while
        # another operator commits. Reuse the caller's writer transaction.
        owned = not self.backend.db.in_transaction
        if owned:
            self.backend.db.execute('BEGIN')
        try:
            vector_checkpoint(self.backend.db, POLICY, GENERATION_POLICY)
        finally:
            if owned:
                self.backend.db.rollback()

    def _sources(self, db):
        columns = {r[1] for r in db.execute('PRAGMA table_info(memories)')}
        if 'vector_revision' not in columns:
            raise ValueError('source requires separately authorized Store invalidation schema setup; migration never upgrades it')
        rows = [dict(r) for r in db.execute(
            'SELECT * FROM memories WHERE namespace=? AND workspace=? ORDER BY id LIMIT ?',
            (self.store.namespace, self.store.workspace, MAX_ROWS + 1))]
        if len(rows) > MAX_ROWS:
            raise ValueError('scope exceeds 10000-row migration bound; no partial plan')
        now = self.store._now(db)
        temporal = {r[0] for r in db.execute(
            'SELECT m.id FROM memories m WHERE m.namespace=? AND m.workspace=? AND '
            + self.store._temporal_eligibility_sql(),
            (self.store.namespace, self.store.workspace, now, now, now))}
        eligible = [r for r in rows if r['id'] in temporal
                    and support_decision(r, threshold=self.store.support_threshold).supported
                    and r['status'] == 'active' and r['stale_status'] in (None, 'current')
                    and r['source'] != 'canary' and r['t_invalid'] is None
                    and r['visibility'] in ('global', 'workspace')
                    and (r['memory_type'] != 'preference' or r['preference_state'] == 'active')]
        retention = [tuple(r) for r in db.execute(
            'SELECT r.* FROM retention r JOIN memories m ON m.id=r.fact_id '
            'WHERE m.namespace=? AND m.workspace=? ORDER BY r.fact_id',
            (self.store.namespace, self.store.workspace))]
        forget = [r[0] for r in db.execute(
            'SELECT event_id FROM forget_events WHERE namespace=? AND workspace=? ORDER BY event_id',
            (self.store.namespace, self.store.workspace))]
        return rows, eligible, digest([rows, retention, forget])

    def _raw(self, keys, table=None):
        table = table or self.backend.table
        return {key: list(row) if (row := self.backend.db.execute(
            f'SELECT vector,metadata FROM {table} WHERE key=?', (key,)).fetchone()) else None
                for key in keys}

    def _scope(self):
        return encoded([self.backend.table, self.store.namespace, self.store.workspace])

    def _head(self):
        if self.backend.db.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?',
                                   ('table', HEADS)).fetchone() is None:
            return None
        row = self.backend.db.execute(f'SELECT generation FROM {HEADS} WHERE scope=?',
                                      (self._scope(),)).fetchone()
        return row[0] if row else None

    def _plan(self, db, model, dimension):
        self._checkpoint()
        source = source_identity(db)
        # identity validates exact model and dimension, even for empty scopes.
        identity({'content': '', 'namespace': self.store.namespace,
                  'workspace': self.store.workspace}, model, dimension)
        rows, eligible, source_hash = self._sources(db)
        keys = [r['id'] for r in eligible]
        before = self._raw(keys)
        incompatible = 0
        missing = 0
        for row in eligible:
            raw = before[row['id']]
            if raw is None:
                missing += 1
            else:
                try:
                    record = json.loads(raw[0]), json.loads(raw[1])
                except (TypeError, ValueError):
                    record = None
                incompatible += not compatible(record, identity(row, model, dimension))
        plan = {'policy': POLICY, 'generation_policy': GENERATION_POLICY,
                'namespace': self.store.namespace, 'workspace': self.store.workspace,
                'source_path': self.source_path, 'vector_path': self.vector_path,
                'source_identity': source,
                'table': self.backend.table, 'model_id': model, 'dimension': dimension,
                'support_threshold': self.store.support_threshold,
                'source_digest': source_hash, 'keys': keys,
                'active_generation': self._head(),
                'active_digest': digest(before),
                'eligible': len(eligible), 'skipped': len(rows) - len(eligible),
                'incompatible': int(incompatible), 'missing': missing,
                'compatible': len(eligible) - int(incompatible) - missing}
        return dict(plan, plan_id=digest(plan))

    def dry_run(self, model, dimension):
        """Read-only inventory: no schema writes, provider calls, or plan files."""
        with self.store._connection() as db:
            db.execute('BEGIN')
            try:
                return self._plan(db, model, dimension)
            finally:
                db.rollback()

    @staticmethod
    def _preflight(provider, plan):
        if getattr(provider, 'model_id', None) != plan['model_id']:
            raise ValueError('explicit provider model does not match plan')
        batch_vectors(provider.embed(['palimpsest vector migration preflight']), 1,
                      plan['model_id'], plan['dimension'])
        if getattr(provider, 'model_id', None) != plan['model_id']:
            raise ValueError('provider changed during preflight')

    @staticmethod
    def _approval(approved):
        if approved is not True:
            raise PermissionError('explicit separate data-write approval required')

    def _schema(self):
        self.backend.db.execute(f'CREATE TABLE IF NOT EXISTS {HEADS} '
                                '(scope TEXT PRIMARY KEY, generation TEXT)')
        self.backend.db.execute(f'''CREATE TABLE IF NOT EXISTS {JOURNAL} (
            id TEXT PRIMARY KEY, scope TEXT NOT NULL, state TEXT NOT NULL,
            plan TEXT NOT NULL, previous TEXT NOT NULL, active_digest TEXT,
            cursor INTEGER NOT NULL DEFAULT 0)''')
        self.backend.db.execute(f'''CREATE UNIQUE INDEX IF NOT EXISTS pm_migration_scope
            ON {JOURNAL}(scope) WHERE state IN ('staging','verified')''')

    def start(self, plan, provider, *, approved=False):
        self._approval(approved)
        if getattr(self.store._transaction_state, 'connection', None) is not None:
            raise ValueError('migration requires its own durable write-intent transaction')
        self._checkpoint()
        with self.store._connection() as db:
            source_identity(db)
        self._preflight(provider, plan)
        generation = uuid.uuid4().hex
        # Staging tables and retained rollback snapshots are not destinations
        # managed by the bounded active-table cleanup worker. Persist an unknown
        # obligation BEFORE any external journal/staging commit, even when the
        # source already has a known research materialization on another backend.
        # Snapshot rollback/absence is not reviewed legacy adoption/retirement.
        from . import vector_invalidation
        with self.store.transaction() as db:
            if self._plan(db, plan['model_id'], plan['dimension']) != plan:
                raise ValueError('plan changed; obtain a new dry run and approval')
            for fact_id in plan['keys']:
                vector_invalidation.enqueue(self.store, db, fact_id)
        with self.store.transaction() as db, self.backend.transaction():
            if self._plan(db, plan['model_id'], plan['dimension']) != plan:
                raise ValueError('plan changed; obtain a new dry run and approval')
            self._schema()
            self.backend.db.execute(f'INSERT INTO {JOURNAL}(id,scope,state,plan,previous) VALUES(?,?,?,?,?)',
                                    (generation, self._scope(), 'staging',
                                     encoded(plan), encoded(self._raw(plan['keys']))))
            self.backend.db.execute(f'CREATE TABLE pm_stage_{generation} '
                                    '(key TEXT PRIMARY KEY, vector TEXT NOT NULL, metadata TEXT NOT NULL)')
        return self.status(generation)

    def _load(self, generation):
        self._checkpoint()
        if (not isinstance(generation, str) or len(generation) != 32
                or any(c not in '0123456789abcdef' for c in generation)):
            raise ValueError('invalid generation ID')
        try:
            row = self.backend.db.execute(f'SELECT * FROM {JOURNAL} WHERE id=?', (generation,)).fetchone()
        except sqlite3.OperationalError:
            raise ValueError('unknown generation') from None
        if row is None:
            raise ValueError('unknown generation')
        result = dict(zip(('id', 'scope', 'state', 'plan', 'previous', 'active_digest', 'cursor'), row))
        result['plan'] = json.loads(result['plan'])
        p = result['plan']
        if (p['namespace'], p['workspace'], p['source_path'], p['vector_path'], p['table'],
                p['support_threshold'], p['policy'], p['generation_policy']) != (
                self.store.namespace, self.store.workspace, self.source_path, self.vector_path,
                self.backend.table, self.store.support_threshold, POLICY, GENERATION_POLICY):
            raise ValueError('generation scope/configuration mismatch')
        check = dict(p)
        plan_id = check.pop('plan_id')
        if digest(check) != plan_id:
            raise ValueError('corrupt generation plan')
        return result

    def status(self, generation):
        row = self._load(generation)
        return {k: row[k] for k in ('id', 'state', 'cursor', 'active_digest')} | {
            'plan_id': row['plan']['plan_id'], 'eligible': row['plan']['eligible'],
            'model_id': row['plan']['model_id'], 'dimension': row['plan']['dimension'],
            'active_generation': self._head(),
            'active_matches': (row['state'] == 'committed' and self._head() == generation
                               and digest(self._raw(row['plan']['keys'])) == row['active_digest'])}

    def _current(self, db, journal, *, active=True):
        p = journal['plan']
        if source_identity(db) != p['source_identity']:
            raise MigrationInvalidated('source database identity changed; abort and replan')
        _, rows, source_hash = self._sources(db)
        if source_hash != p['source_digest'] or [r['id'] for r in rows] != p['keys']:
            raise MigrationInvalidated('source/forget/eligibility changed; abort and replan')
        if active and (digest(self._raw(p['keys'])) != p['active_digest']
                       or self._head() != p['active_generation']):
            raise MigrationInvalidated('active vectors changed; abort and replan')
        return rows

    def _stage(self, generation):
        # Reuse backend upsert/get validation on the same transactional connection.
        stage = object.__new__(SQLiteVectorStore)
        stage.db, stage.table, stage._atomic = self.backend.db, 'pm_stage_' + generation, True
        return stage

    @invalidates_snapshot
    def resume(self, generation, provider, *, approved=False, batch_size=32):
        """One bounded batch. Durable cursor advances with staging, never before it."""
        self._approval(approved)
        if type(batch_size) is not int or not 1 <= batch_size <= 256:
            raise ValueError('batch_size must be 1..256')
        journal = self._load(generation)
        if journal['state'] != 'staging':
            raise ValueError('generation is not staging')
        with self.store._connection() as db:
            rows = self._current(db, journal)
        self._preflight(provider, journal['plan'])
        start = journal['cursor']
        pending = rows[start:start + batch_size]
        p = journal['plan']
        vectors = batch_vectors(provider.embed([r['content'] for r in pending]), len(pending),
                                p['model_id'], p['dimension']) if pending else []
        with self.store.transaction() as db, self.backend.transaction():
            current = self._load(generation)
            if current['state'] != 'staging' or current['cursor'] != start:
                raise ValueError('concurrent migration progress; reload generation')
            self._current(db, current)
            if getattr(provider, 'model_id', None) != p['model_id']:
                raise ValueError('provider changed during batch')
            stage = self._stage(generation)
            for row, vector in zip(pending, vectors):
                stage.upsert(row['id'], vector, identity(row, p['model_id'], p['dimension']))
            cursor = start + len(pending)
            state = 'staging'
            if cursor == len(rows):
                self._verify(generation, rows, p)
                state = 'verified'
            self.backend.db.execute(f'UPDATE {JOURNAL} SET cursor=?,state=? WHERE id=?',
                                    (cursor, state, generation))
        return self.status(generation)

    def _verify(self, generation, rows, plan):
        stage = self._stage(generation)
        if stage.db.execute(f'SELECT count(*) FROM {stage.table}').fetchone()[0] != len(rows):
            raise ValueError('staging cardinality mismatch')
        for row in rows:
            try:
                record = stage.get(row['id'])
            except ValueError:
                record = None
            if not compatible(record, identity(row, plan['model_id'], plan['dimension'])):
                raise ValueError('staging verification failed')

    @invalidates_snapshot
    def commit(self, generation, *, approved=False):
        self._approval(approved)
        with self.store.transaction() as db, self.backend.transaction():
            journal = self._load(generation)
            if journal['state'] != 'verified':
                raise ValueError('generation must be verified; commit replay refused')
            rows = self._current(db, journal)
            self._verify(generation, rows, journal['plan'])
            stage = self._stage(generation)
            for row in rows:
                vector, meta = stage.get(row['id'])
                self.backend.upsert(row['id'], vector, meta)
            active_hash = digest(self._raw(journal['plan']['keys']))
            self.backend.db.execute(f'UPDATE {JOURNAL} SET state=?,active_digest=? WHERE id=?',
                                    ('committed', active_hash, generation))
            self.backend.db.execute(f'INSERT OR REPLACE INTO {HEADS} VALUES(?,?)',
                                    (self._scope(), generation))
        return self.status(generation)

    def rollback(self, generation, *, approved=False):
        """Restore exact previous records only if source and active CAS still match.

        Before activation this discards staging; after activation changed/forgotten
        sources or concurrent writes fail closed rather than resurrecting vectors.
        """
        self._approval(approved)
        with self.store.transaction() as db, self.backend.transaction():
            journal = self._load(generation)
            if journal['state'] not in ('staging', 'verified', 'invalidated', 'committed'):
                raise ValueError('rollback replay refused')
            if journal['state'] == 'committed':
                if self._head() != generation:
                    raise ValueError('active generation changed; rollback refused')
                self._current(db, journal, active=False)
                if digest(self._raw(journal['plan']['keys'])) != journal['active_digest']:
                    raise ValueError('active generation changed; rollback refused')
                previous = json.loads(journal['previous'])
                if digest(previous) != journal['plan']['active_digest']:
                    raise ValueError('corrupt rollback snapshot')
                for key, raw in previous.items():
                    if raw is None:
                        self.backend.delete(key)
                    else:
                        # Preserve legacy/malformed bytes, not a provenance upgrade.
                        self.backend.db.execute(f'INSERT OR REPLACE INTO {self.backend.table} VALUES(?,?,?)',
                                                (key, *raw))
                self.backend.db.execute(f'INSERT OR REPLACE INTO {HEADS} VALUES(?,?)',
                                        (self._scope(), journal['plan']['active_generation']))
            self.backend.db.execute(f'DROP TABLE IF EXISTS pm_stage_{generation}')
            self.backend.db.execute(f'UPDATE {JOURNAL} SET state=?,previous=? WHERE id=?',
                                    ('rolled_back', '{}', generation))
        return self.status(generation)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('dry-run', 'start', 'resume', 'status', 'commit', 'rollback'))
    parser.add_argument('--source-db', required=True)
    parser.add_argument('--vector-db', required=True)
    parser.add_argument('--namespace', required=True)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--model')
    parser.add_argument('--dimension', type=int)
    parser.add_argument('--plan-id')
    parser.add_argument('--generation')
    parser.add_argument('--provider-url')
    parser.add_argument('--approve-data-writes', action='store_true')
    args = parser.parse_args(argv)
    write = args.action not in ('dry-run', 'status')
    if write and not args.approve_data_writes:
        parser.error('--approve-data-writes is required')
    if not Path(args.vector_db).is_file() or not Path(args.source_db).is_file():
        parser.error('existing source and vector databases required')
    # Reject aliases before SQLite opens a second WAL path to the same inode.
    if Path(args.vector_db).samefile(args.source_db):
        parser.error('separate source and vector database files required')
    # Admission is read-only before any writable backend constructor could
    # create its default active table and disguise an incomplete database.
    with closing(sqlite3.connect(Path(args.source_db).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        source_identity(db)
    with closing(sqlite3.connect(Path(args.vector_db).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        vector_checkpoint(db, POLICY, GENERATION_POLICY)
        db.execute('SELECT key,vector,metadata FROM palimpsest_vectors LIMIT 0')
    store = Store(args.source_db, namespace=args.namespace, workspace=args.workspace,
                  initialize=False, read_only=not write)
    backend = SQLiteVectorStore(args.vector_db, read_only=not write)
    try:
        migration = VectorMigration(store, backend, trusted_local=True)
        if args.action in ('dry-run', 'start'):
            plan = migration.dry_run(args.model, args.dimension)
            if args.action == 'dry-run':
                result = plan
            elif args.plan_id != plan['plan_id']:
                parser.error('matching --plan-id from reviewed dry-run required')
            else:
                result = migration.start(plan, _provider(args, parser), approved=True)
        elif args.action == 'resume':
            result = migration.resume(args.generation, _provider(args, parser), approved=True)
        elif args.action == 'status':
            result = migration.status(args.generation)
        else:
            result = getattr(migration, args.action)(args.generation, approved=True)
        print(encoded(result))
    finally:
        backend.close()


def _provider(args, parser):
    if not args.provider_url or not args.model:
        parser.error('explicit --provider-url and --model required; no ambient provider selection')
    from .embedding_provider import RemoteGPUEmbeddingProvider
    # No environment URL/model and no automatic remote opt-in. Key stays in env.
    import os
    return RemoteGPUEmbeddingProvider(args.provider_url, args.model,
                                      api_key=os.environ.get('REMOTE_GPU_API_KEY'))


if __name__ == '__main__':
    main()
