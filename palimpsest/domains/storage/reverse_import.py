"""Bounded, all-or-nothing copy of a dedicated current-fact authority."""
import json
import math
import os
import re
import tempfile
from pathlib import Path

from palimpsest.domains.opensearch.authority import OpenSearchAuthority, _digest, _string
from palimpsest.domains.opensearch.search_envelope import complete_search_execution
from .sqlite_authority_import import _count, _refresh, _row_digest
from .sqlite_authority_source import _IMPORT_CATEGORIES, _time, digest
from .sqlite_opensearch_migration import MigrationRefused, _canonical, _REQUIRED_META
from palimpsest.store import Store, extract_entities

_LIMIT = 1000
_SEARCH = '/_search?allow_partial_search_results=false&search_pipeline=_none&preference=_primary'
_META = {'_index', '_id', '_seq_no', '_primary_term', '_type'}
_EMPTY = ('history', 'temporal_history', 'revision_retention', 'revision_expiry', 'revision_retention_request')
_FIELDS = {'namespace', 'workspace', 'state', 'revision', 'updated_at', 'valid_from', 'valid_to',
           'expires_at', 'creation_digest', 'content', 'source', 'category', 'entity_keys', 'model', 'vector', *_EMPTY}


def _forward_proof(path, authority, identity, count):
    # A 64-hex ID could instead be a request binding or owned projection.
    # Admit only exact rows of a complete, trusted current-only import.
    if not path.is_absolute() or path.is_symlink() or not path.is_file() or path.stat().st_size > 1_000_000:
        raise MigrationRefused('private forward checkpoint required')
    data = path.read_bytes()
    state = json.loads(data)
    destination = {k: identity[k] for k in ('cluster_uuid', 'index_uuid', 'index')}
    destination.update(authority.scope, model=authority.model, dimension=authority.backend.dimension,
                       contract='authority-current-fact-v2')
    expected = {'format': 'palimpsest-sqlite-authority-current-v2', **authority.scope,
                'source': {**_REQUIRED_META, 'database_id': state['source']['database_id']},
                'source_digest': state['source_digest'], 'destination': destination, 'planned_count': count,
                'cursor': count, 'digests': state['digests'], 'pending': []}
    if (data != _canonical(expected).encode() or not isinstance(state['digests'], list)
            or not isinstance(state['source']['database_id'], str) or not state['source']['database_id']
            or not re.fullmatch('[0-9a-f]{64}', state['source_digest'])
            or len(state['digests']) != count or len(set(state['digests'])) != count):
        raise MigrationRefused('incomplete or mismatched forward checkpoint')
    return state


def _fact(authority, hit, imported):
    ident = hit['_id']
    doc = authority._read(ident)  # Realtime GET, including native scope/model/vector validation.
    if (not authority._current(doc, ident) or set(doc) - _META - {'found', '_source', '_version'}
            or type(doc.get('_version')) is not int or doc['_version'] != 1
            or any(type(hit.get(k)) is not int or hit[k] != doc[k] for k in ('_seq_no', '_primary_term'))):
        raise MigrationRefused('source changed or was incomplete')
    row = doc['_source']
    if (set(row) != _FIELDS or row['revision'] != 1 or any(row[k] != [] for k in _EMPTY)
            or row['expires_at'] is not None or row['valid_to'] is not None
            or not isinstance(row['vector'], list) or not math.isclose(math.hypot(*row['vector']), 1., rel_tol=1e-6)
            or row['category'] not in _IMPORT_CATEGORIES):
        raise MigrationRefused('unsupported fact metadata')
    content = _string(row['content'], 'content', 4096)
    source = _string(row['source'], 'source', 256)
    if (source == 'canary' or source.startswith(('document:', 'candidate-review:'))
            or row['entity_keys'] != [e.casefold() for e in extract_entities(content)]):
        raise MigrationRefused('derived or noncanonical fact')
    _time(row['updated_at'])
    if not imported or row['valid_from'] is not None:
        _time(row['valid_from'])
    args = content, source, row['category']
    if imported:
        if len(ident) != 64 or _row_digest(ident, row) not in imported:
            raise MigrationRefused('forward readback mismatch')
    elif len(ident) != 32 or row['creation_digest'] not in (_digest(*args), _digest(*args, row['valid_from'])):
        raise MigrationRefused('not a standalone native creation')
    fact = (ident, authority.namespace, authority.workspace, *args, row['updated_at'], row['valid_from'])
    return fact, digest([ident, doc['_seq_no'], doc['_primary_term'], row])


def _identity(authority):
    identity = authority.identity()
    # The shared authority verifier permits _source filters for retrieval.
    # A filtered GET cannot prove absence of unsupported metadata.
    mapping = authority.backend._request('GET', '')
    index_id, _ = authority._check_mapping(mapping)
    if (index_id != identity['index_uuid'] or '_source' in mapping[authority.backend.index]['mappings']
            or authority.revision_retention_generation == 'legacy'):
        raise MigrationRefused('unverifiable source mapping')
    return identity


def _snapshot(authority, checkpoint, *, refresh):
    if refresh:
        _refresh(authority)
    identity = _identity(authority)
    count = _count(authority)
    if not 1 <= count <= _LIMIT:
        raise MigrationRefused('unsupported authority size or generation')
    response = authority.backend._request('GET', _SEARCH, {
        'size': count, 'track_total_hits': True, '_source': False,
        'seq_no_primary_term': True, 'query': {'match_all': {}},
    })
    if not complete_search_execution(response) or response['_shards']['skipped']:
        raise MigrationRefused('incomplete search')
    total = response['hits']['total']
    hits = response['hits']['hits']
    if (total['relation'] != 'eq' or type(total['value']) is not int or total['value'] != count
            or not isinstance(hits, list) or len(hits) != count):
        raise MigrationRefused('incomplete inventory')
    proof = _forward_proof(checkpoint, authority, identity, count) if checkpoint is not None else None
    imported = set(proof['digests']) if proof else None
    rows = {}
    for hit in hits:
        if (hit['_index'] != authority.backend.index or hit['_id'] in rows
                or set(hit) - _META - {'_score'}):
            raise MigrationRefused('ambiguous inventory')
        rows[hit['_id']] = _fact(authority, hit, imported)
    if _identity(authority) != identity:
        raise MigrationRefused('source identity changed')
    facts, proofs = zip(*(rows[k] for k in sorted(rows)), strict=True)
    source = {**identity, **authority.scope, 'schema': authority.schema, 'model': authority.model,
              'dimension': authority.backend.dimension, 'revision_retention': authority.revision_retention_generation}
    if proof:
        source['forward_checkpoint_digest'] = digest(proof)
    return {'source': source, 'source_digest': digest(proofs), 'planned_count': count}, facts


def _unused(path):
    if (os.name != 'posix' or not path.is_absolute() or not path.parent.is_dir() or path.parent.resolve() != path.parent
            or path.name.endswith(('-wal', '-shm', '-journal'))
            or any(os.path.lexists(str(path) + s) for s in ('', '-wal', '-shm', '-journal'))):
        raise MigrationRefused('new dedicated destination required')
    parent = path.parent.stat()
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise MigrationRefused('private destination directory required')
    return parent.st_dev, parent.st_ino


def _stage(path, facts):
    store = Store(path, facts[0][1], facts[0][2])
    path.chmod(0o600)
    columns = 'id,namespace,workspace,content,source,category,created_at,t_valid'
    # Insert once: updating IDs or timestamps after remember can invalidate
    # projections or enqueue cleanup. Do not invent verified provenance.
    with store.transaction() as db:
        for fact in facts:
            db.execute(f"""INSERT INTO memories({columns},support_score,provenance_complete,threshold_version)
                           VALUES(?,?,?,?,?,?,?,?,1.0,1,'support-v1')""", fact)
            store._link_entities(db, fact[0], extract_entities(fact[3]))
    with store.read_connection() as db:
        actual = tuple(map(tuple, db.execute(f'SELECT {columns} FROM memories ORDER BY id')))
        entities = {tuple(row) for row in db.execute('SELECT memory_id,entity_name FROM memory_entities')}
        expected = {(fact[0], entity) for fact in facts for entity in extract_entities(fact[3])}
        fts = tuple(map(tuple, db.execute('''SELECT m.id, f.content FROM memories m
                                            JOIN memory_fts f ON f.rowid=m.rowid ORDER BY m.id''')))
        if (actual != facts or entities != expected or fts != tuple((f[0], f[3]) for f in facts)
                or db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok'
                or db.execute('PRAGMA foreign_key_check').fetchone() is not None
                or db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete'):
            raise MigrationRefused('staging readback failed')
    with path.open('rb') as stream:
        os.fsync(stream.fileno())


def import_authority(authority, target, *, reviewed_plan=None, writers_stopped=False, forward_checkpoint=None):
    """Preview by default. Apply only under the operator's external writer fence."""
    apply = reviewed_plan is not None
    if not isinstance(authority, OpenSearchAuthority) or (apply and writers_stopped is not True):
        raise MigrationRefused('verified authority and writer fence required')
    target = Path(target)
    directory_id = _unused(target)
    snapshot, facts = _snapshot(authority, forward_checkpoint, refresh=apply)
    report = {'format': 'palimpsest-reverse-current-v1', **snapshot, 'destination': str(target)}
    report['plan_id'] = digest([report, directory_id])
    if not apply:
        return {**report, 'status': 'dry_run', 'verified_count': 0}
    if reviewed_plan != report['plan_id']:
        raise MigrationRefused('reviewed plan mismatch')
    with tempfile.TemporaryDirectory(dir=target.parent, prefix='.reverse-') as directory:
        staged = Path(directory) / 'facts.db'
        _stage(staged, facts)
        if _snapshot(authority, forward_checkpoint, refresh=True) != (snapshot, facts):
            raise MigrationRefused('authority changed during import')
        if _unused(target) != directory_id:
            raise MigrationRefused('destination directory changed')
        os.link(staged, target)  # Same filesystem, atomic create; never replace even in a race.
    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return {**report, 'status': 'verified', 'verified_count': len(facts)}
