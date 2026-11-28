"""Read-only compatibility/checkpoint preconditions for the local vector operator.

These checks do not migrate the general Store or certify its entire schema.
Callers must hold a consistent SQLite read or writer transaction for vectors.
"""
import hashlib
import json
import sqlite3

SOURCE_SCHEMA = ('2', 'p2-operations-reliability-1')
JOURNAL = 'palimpsest_vector_migrations'
HEADS = 'palimpsest_vector_heads'


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_encoded(value).encode()).hexdigest()


def source_identity(db):
    """Narrow existing-schema precondition; suitable for parent integration review."""
    try:
        meta = dict(db.execute('SELECT key,value FROM schema_meta'))
        if ((meta.get('schema_version'), meta.get('migration_id')) != SOURCE_SCHEMA
                or not isinstance(meta.get('database_id'), str) or not meta['database_id']):
            raise ValueError()
        required = {
            'memories': {'id', 'namespace', 'workspace', 'content', 'source', 'status',
                         'stale_status', 't_invalid', 'visibility', 'memory_type', 'preference_state'},
            'retention': {'fact_id', 'expires_at', 'policy'},
            'forget_events': {'event_id', 'namespace', 'workspace'},
        }
        for table, columns in required.items():
            if not columns.issubset({r[1] for r in db.execute(f'PRAGMA table_info({table})')}):
                raise ValueError()
        return {key: meta[key] for key in ('schema_version', 'migration_id', 'database_id')}
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise ValueError('source compatibility precondition failed') from None


def _generation(value):
    return isinstance(value, str) and len(value) == 32 and all(c in '0123456789abcdef' for c in value)


def vector_checkpoint(db, policy, generation_policy):
    """Reject partial/unknown checkpoints without repairing or advancing them.

    This is structural crash-state validation, not authentication against an owner
    rewriting both the vectors and their journal, nor a current-source attestation.
    """
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        stages = {name for name in tables if name.startswith('pm_stage_')}
        present = tables & {JOURNAL, HEADS}
        if not present:
            if stages:
                raise ValueError()
            return
        if present != {JOURNAL, HEADS}:
            raise ValueError()
        index = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='pm_migration_scope'").fetchone()
        expected_index = (f"CREATE UNIQUE INDEX pm_migration_scope ON {JOURNAL}(scope) "
                          "WHERE state IN ('staging','verified')")
        if index is None or ''.join(index[0].split()).lower() != ''.join(expected_index.split()).lower():
            raise ValueError()
        layouts = {JOURNAL: ['id', 'scope', 'state', 'plan', 'previous', 'active_digest', 'cursor'],
                   HEADS: ['scope', 'generation']}
        for table, layout in layouts.items():
            if [r[1] for r in db.execute(f'PRAGMA table_info({table})')] != layout:
                raise ValueError()
        rows, parents, expected_stages, reserved = {}, {}, set(), set()
        for generation, scope, state, raw_plan, previous, active_digest, cursor in db.execute(
                f'SELECT id,scope,state,plan,previous,active_digest,cursor FROM {JOURNAL}'):
            if not _generation(generation) or state not in (
                    'staging', 'verified', 'committed', 'invalidated', 'rolled_back'):
                raise ValueError()
            plan = json.loads(raw_plan)
            reviewed = dict(plan)
            plan_id = reviewed.pop('plan_id')
            if (_digest(reviewed) != plan_id or plan['policy'] != policy
                    or plan['generation_policy'] != generation_policy
                    or scope != _encoded([plan['table'], plan['namespace'], plan['workspace']])):
                raise ValueError()
            source = plan['source_identity']
            if ((source['schema_version'], source['migration_id']) != SOURCE_SCHEMA
                    or not isinstance(source['database_id'], str) or not source['database_id']):
                raise ValueError()
            keys = plan['keys']
            if (not isinstance(keys, list) or any(not isinstance(k, str) or not k for k in keys)
                    or len(set(keys)) != len(keys) or type(cursor) is not int
                    or not 0 <= cursor <= len(keys) or type(plan['eligible']) is not int
                    or plan['eligible'] != len(keys)):
                raise ValueError()
            if state in ('staging', 'verified'):
                if scope in reserved:
                    raise ValueError()
                reserved.add(scope)
            if state in ('verified', 'committed') and cursor != len(keys):
                raise ValueError()
            if state == 'committed' and (not isinstance(active_digest, str) or len(active_digest) != 64):
                raise ValueError()
            saved = json.loads(previous)
            if state in ('staging', 'verified', 'committed'):
                if not isinstance(saved, dict) or set(saved) != set(keys) or _digest(saved) != plan['active_digest']:
                    raise ValueError()
                stage = 'pm_stage_' + generation
                expected_stages.add(stage)
                if stage not in stages or [r[1] for r in db.execute(f'PRAGMA table_info({stage})')] != [
                        'key', 'vector', 'metadata']:
                    raise ValueError()
                actual = [r[0] for r in db.execute(f'SELECT key FROM {stage} ORDER BY key')]
                if actual != sorted(keys[:cursor]):
                    raise ValueError()
            elif saved != {}:
                raise ValueError()
            rows[generation] = (scope, state)
            parents[generation] = plan['active_generation']
        reachable = set()
        if stages != expected_stages:
            raise ValueError()
        for scope, generation in db.execute(f'SELECT scope,generation FROM {HEADS}'):
            path = set()
            while generation is not None:
                if generation in path or rows.get(generation) != (scope, 'committed'):
                    raise ValueError()
                path.add(generation)
                generation = parents[generation]
            reachable.update(path)
        if reachable != {g for g, (_, state) in rows.items() if state == 'committed'}:
            raise ValueError()
    except (ValueError, KeyError, TypeError, OverflowError, sqlite3.Error):
        raise ValueError('unsafe or incompatible vector migration checkpoint') from None
