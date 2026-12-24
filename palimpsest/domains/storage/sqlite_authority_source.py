"""Read-only admission of SQLite fact chains for the native authority importer."""
import hashlib
import re
from dataclasses import dataclass
from itertools import pairwise

from . import schema
from palimpsest.domains.opensearch.authority import _string
from .sqlite_opensearch_migration import (
    MigrationRefused,
    _canonical,
    _check_current_layout,
)
from palimpsest.store import extract_entities
from palimpsest.domains.retrieval.temporal import instant_value

_POLICY = 'correction-lineage-v1'
# Keep source admission versioned independently of native write categories.
_IMPORT_CATEGORIES = frozenset({'general', 'user_pref', 'fact', 'procedure', 'preference'})
_EVENT_COLUMNS = frozenset(['event_id', 'namespace', 'workspace', 'old_fact_id', 'new_fact_id', 'old_source', 'source_ref', 'old_content_sha256', 'new_content_sha256', 'actor', 'request_id', 'policy_version', 'effective_at', 'created_at'])
_STORE_DEFAULTS = dict(document_name=None, support_score='1.0', provenance_complete='1',
                       threshold_version='support-v1', rejection_reason=None, visibility='global',
                       owner_agent=None, owner_deployment=None, stale_status='current', stale_checked_at=None,
                       stale_source_hash=None, stale_source_version=None, conflict_status=None,
                       conflict_group=None, filtered_reason=None)
# These tables are SQLite engine, verified schema ledger or derived FTS state,
# not independent records. Never exempt unknown tables by name prefix.
_INTERNAL_TABLES = frozenset({'sqlite_sequence', 'sqlite_stat1', 'sqlite_stat4', schema.CHECKPOINTS,
    'memory_fts', 'memory_fts_config', 'memory_fts_content', 'memory_fts_data', 'memory_fts_docsize', 'memory_fts_idx'})


def digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


@dataclass
class Snapshot:
    chains: list
    cleanup_count: int


def _outside_scope():
    raise MigrationRefused('source contains state outside native fact migration scope')


def _bad_lineage():
    raise MigrationRefused('source contains incomplete or inconsistent correction lineage')


def _time(value):
    # Restrict to strings the native date mapping can index, without silently
    # changing the stored instant or inventing a missing start.
    if not isinstance(value, str) or not re.fullmatch(
            r'[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}:[0-9]{2}'
            r'(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2}))?', value):
        raise MigrationRefused('source contains an unrepresentable timestamp or interval')
    parsed = instant_value(value)
    if parsed is None:
        raise MigrationRefused('source contains an unrepresentable timestamp or interval')
    return parsed


def event_id(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}|[0-9a-f]{64}', value):
        return value
    if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value):
        return value.replace('-', '')  # Native event IDs use unhyphenated hex.
    _bad_lineage()


def _events(db, tables, scope, rows):
    if 'correction_events' not in tables or not db.execute('SELECT 1 FROM correction_events LIMIT 1').fetchone():
        return {}
    info = {r[1]: r for r in db.execute('PRAGMA table_xinfo(correction_events)')}
    if (set(info) != _EVENT_COLUMNS or info['event_id'][5] != 1
            or any(r[2].upper() != 'TEXT' or r[6] for r in info.values())):
        _bad_lineage()
    events, seen = {}, set()
    for event in map(dict, db.execute('SELECT * FROM correction_events')):
        before, after = event['old_fact_id'], event['new_fact_id']
        if (event['namespace'], event['workspace']) != scope:
            if before in rows or after in rows:
                _bad_lineage()
            continue
        ident = event_id(event['event_id'])
        if before not in rows or after not in rows or before in events or ident in seen:
            _bad_lineage()
        events[before] = event
        seen.add(ident)
    return events


def _check_record(row):
    _string(row['id'], 'id', 4096)
    _string(row['content'], 'content', 4096)
    _string(row['source'], 'source', 256)
    if (row['category'] not in _IMPORT_CATEGORIES or row['memory_type'] != 'fact'
            or row['preference_state'] is not None or row['source'] == 'canary'
            or row['status'] not in ('active', 'superseded')):
        _outside_scope()
    created = _time(row['created_at'])
    # Only the active leaf's created_at becomes the millisecond sort key
    # updated_at. Historical timestamps are read at full precision from _source.
    if row['status'] == 'active' and created % 1000:
        raise MigrationRefused('active created_at has sub-millisecond precision in indexed updated_at')
    start = _time(row['t_valid']) if row['t_valid'] is not None else None
    end = _time(row['t_invalid']) if row['t_invalid'] is not None else None
    if end is not None and (start is None or end < start or (end == start and row['status'] == 'active')):
        raise MigrationRefused('source contains an unrepresentable validity interval')


def _check_edge(parent, child, event):
    if (event is None or event['new_fact_id'] != child['id'] or event['policy_version'] != _POLICY
            or event['old_source'] != parent['source'] or event['source_ref'] != child['source']
            or event['old_content_sha256'] != hashlib.sha256(parent['content'].encode()).hexdigest()
            or event['new_content_sha256'] != hashlib.sha256(child['content'].encode()).hexdigest()
            or child['category'] != parent['category'] or parent['t_valid'] is None
            or parent['t_invalid'] is None or child['t_valid'] is None
            or _time(event['effective_at']) != _time(parent['t_invalid'])
            or _time(event['effective_at']) != _time(child['t_valid'])):
        _bad_lineage()
    _time(event['created_at'])
    _string(event['actor'], 'actor', 256)
    if event['request_id'] is not None:
        _string(event['request_id'], 'request id', 256)


def _chains(rows, events):
    visited, chains = set(), []
    for root in rows.values():
        if root['parent_id'] is not None:
            continue
        if root['chain_root'] is not None:
            _bad_lineage()
        chain = []
        current = root
        while True:
            if current['id'] in visited:
                _bad_lineage()
            visited.add(current['id'])
            chain.append(current)
            next_id = current['superseded_by']
            if next_id is None:
                if current['status'] != 'active':
                    _bad_lineage()
                break
            child = rows.get(next_id)
            if (child is None or current['status'] != 'superseded' or child['parent_id'] != current['id']
                    or child['chain_root'] != root['id']):
                _bad_lineage()
            current = child
        lineage = []
        requests = set()
        for parent, child in pairwise(chain):
            event = events.pop(parent['id'], None)
            if event is None:
                raise MigrationRefused('source correction event is missing')
            _check_edge(parent, child, event)
            request = event['request_id']
            if request is not None:
                if request in requests:
                    _bad_lineage()
                requests.add(request)
            lineage.append(event)
        chains.append((chain, lineage))
    if len(visited) != len(rows) or events:
        _bad_lineage()
    return chains


def _check_store_fields(db, rows, chains):
    for chain, events in chains:
        for item, event in zip(chain, [None, *events], strict=True):
            expected = (None, None, None) if event is None else (
                'correction-event:' + event['event_id'], event['new_content_sha256'], _POLICY)
            if (any(item[k] != v for k, v in _STORE_DEFAULTS.items())
                    or item['provenance_status'] != 'verified'
                    or tuple(item[k] for k in ('provenance_ref', 'provenance_hash', 'provenance_version')) != expected
                    or not re.fullmatch(r'[0-9a-f]{32}', item['vector_revision'])):
                _outside_scope()
    links = {(r[0], r[1]) for r in db.execute('SELECT memory_id,entity_name FROM memory_entities')}
    expected = {(item['id'], name) for item in rows.values() for name in extract_entities(item['content'])}
    if links != expected or {r[0] for r in db.execute('SELECT name FROM entities')} != {name for _, name in expected}:
        _outside_scope()


def _cleanup(db, rows, enabled):
    jobs = list(map(dict, db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY job_id')))
    # Leave only the Store's correction-triggered, never-acknowledged vector
    # work on SQLite. This is not an acknowledgment or permission to retire it.
    for job in jobs:
        row = rows.get(job['fact_id'])
        if (row is None or row['status'] != 'superseded' or job['namespace'] != row['namespace']
                or job['workspace'] != row['workspace'] or job['resource'] != 'vector_store'
                or job['status'] != 'pending' or job['retry_count'] != 0 or job['unknown_target'] != 1
                or any(job[k] is not None for k in ('last_error', 'completed_at', 'not_before'))):
            _outside_scope()
    if jobs and not enabled:
        raise MigrationRefused('source vector cleanup obligations must stay on SQLite; explicit opt-in required')
    return jobs


def inspect_snapshot(db, namespace, workspace, tables, meta, *, allow_source_vector_cleanup):
    store_layout = schema.CHECKPOINTS in tables
    admitted = {'schema_meta', 'memories', 'correction_events'}
    meta_keys = {'schema_version', 'migration_id', 'database_id'}
    if store_layout:
        schema.validate(db)
        admitted |= _INTERNAL_TABLES | {'entities', 'memory_entities', 'forget_cleanup_jobs'}
        meta_keys |= {'audit_chain_version', 'audit_chain_legacy_max_id', 'vector_mutation_generation'}
        if meta.get('audit_chain_legacy_max_id') != '0':
            _outside_scope()
    else:
        _check_current_layout(db)
        admitted |= {'sqlite_sequence', 'sqlite_stat1', 'sqlite_stat4'}
    if set(meta) - meta_keys:
        _outside_scope()
    for table in sorted(tables - admitted):
        quoted = '"' + table.replace('"', '""') + '"'
        if db.execute(f'SELECT 1 FROM {quoted} LIMIT 1').fetchone():
            _outside_scope()
    scope = namespace, workspace
    records = list(map(dict, db.execute('SELECT * FROM memories WHERE namespace=? AND workspace=? ORDER BY id', scope)))
    for row in records:
        _check_record(row)
    rows = {row['id']: row for row in records}
    # Detect inbound edges declared by a foreign row, not just outbound edges
    # that fail during the scoped walk. Join rather than loading foreign text.
    if db.execute('''SELECT 1 FROM memories AS scoped JOIN memories AS outside
            ON scoped.id IN (outside.parent_id, outside.superseded_by, outside.chain_root)
            WHERE scoped.namespace=? AND scoped.workspace=?
            AND (outside.namespace!=? OR outside.workspace!=?) LIMIT 1''', (*scope, *scope)).fetchone():
        _bad_lineage()
    chains = _chains(rows, _events(db, tables, scope, rows))
    jobs = []
    if store_layout:
        _check_store_fields(db, rows, chains)
        jobs = _cleanup(db, rows, allow_source_vector_cleanup)
    # Keep the supported legacy unlinked snapshot digest stable.
    proof = [records, [events for _, events in chains], jobs, meta] if store_layout or any(e for _, e in chains) else records
    return Snapshot(chains, len(jobs)), digest(proof)
