"""Import the narrow SQLite current-fact subset into an existing authority.

This is not a full migration: histories and other unsupported state are refused.
The operator must fence source and destination writers for the entire import,
run just one importer, and retain the private, operator-owned checkpoint.
"""
import hashlib
import json
import os
import re
from pathlib import Path

from .native_search_backends import WriteConflict
from .opensearch_authority import _CATEGORIES, OpenSearchAuthority, _string
from .sqlite_opensearch_migration import (
    MigrationRefused,
    _canonical,
    _source,
    _write_checkpoint,
    deterministic_id,
)
from .temporal import instant_value


def _digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _row_digest(ident, row):
    return _digest(['sqlite-authority-import-row-v2', ident, row])


def _new_row(authority, item):
    digest = _digest(['sqlite-authority-import-v1', {'source_record_id': item['id'], **item}])
    row = authority._active(item['content'], item['source'], item['category'], 1, digest,
                            valid_from=item['t_valid'], valid_to=item['t_invalid'])
    row['updated_at'] = item['created_at']
    return row


def _read(authority, ident):
    authority.verify()
    doc = authority._read(ident)
    return None if doc is None else doc['_source']


def _count(authority):
    authority.verify()
    response = authority.backend._request('GET', '/_count')
    shards = response.get('_shards') if isinstance(response, dict) else None
    if (not isinstance(shards, dict) or shards.get('failed') != 0
            or type(response.get('count')) is not int):
        raise MigrationRefused('authority count was incomplete')
    authority.verify()
    return response['count']


def _save(checkpoint, state):
    # The plan must survive a lost write acknowledgment (including a crash).
    # Sync the rename and any newly created directory entries before writing remotely.
    parent = checkpoint.parent
    directories = [parent]
    while not parent.exists():
        parent = parent.parent
        directories.append(parent)
    _write_checkpoint(checkpoint, state)
    for directory in directories:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _load(checkpoint, binding, ids):
    state = {**binding, 'cursor': 0, 'digests': [], 'pending': []}
    if not checkpoint.exists():
        return state
    try:
        state = json.loads(checkpoint.read_text(encoding='utf-8'))
        if not isinstance(state, dict) or any(state.get(k) != v for k, v in binding.items()):
            raise ValueError
        cursor, digests, pending = state['cursor'], state['digests'], state['pending']
        if (type(cursor) is not int or not isinstance(digests, list) or not isinstance(pending, list)
                or not 0 <= cursor <= len(digests) <= len(ids) or len(pending) > 1000
                or len(pending) != len(digests) - cursor
                or any(not isinstance(d, str) or not re.fullmatch('[0-9a-f]{64}', d) for d in digests)
                or any(not isinstance(row, dict) or _row_digest(ids[i], row) != digests[i]
                       for i, row in enumerate(pending, cursor))):
            raise ValueError
    except (OSError, ValueError, KeyError, RecursionError):
        raise MigrationRefused('migration checkpoint does not match source and destination or is unreadable') from None
    return state


def _import(authority, identity, rows, source_digest, checkpoint, dry_run, batch_size):
    namespace, workspace = authority.namespace, authority.workspace
    ids = []
    for item in rows:
        try:
            _string(item['content'], 'content', 4096)
            _string(item['source'], 'source', 256)
            _string(item['created_at'], 'created_at', 64)
            if item['category'] not in _CATEGORIES or instant_value(item['created_at']) is None:
                raise ValueError('unsupported category or timestamp')
        except (ValueError, TypeError) as exc:
            raise MigrationRefused('source record cannot be represented by authority') from exc
        ids.append(deterministic_id(identity['database_id'], namespace, workspace, item['id']))

    authority.verify()
    cluster, index_uuid = authority._pin
    scope = {'namespace': namespace, 'workspace': workspace}
    destination = {'cluster_uuid': cluster, 'index_uuid': index_uuid, 'index': authority.backend.index,
                   **scope, 'model': authority.model, 'dimension': authority.backend.dimension,
                   'contract': 'authority-current-fact-v2'}
    binding = {'format': 'palimpsest-sqlite-authority-current-v2', 'source': identity,
               'source_digest': source_digest, **scope, 'destination': destination, 'planned_count': len(rows)}
    state = _load(checkpoint, binding, ids)
    report = {'planned_count': len(rows), 'source_digest': source_digest, 'destination': destination, 'scope': scope}
    if dry_run:
        return {**report, 'status': 'dry_run', 'verified_count': 0}
    if not checkpoint.exists():
        _save(checkpoint, state)

    cursor, digests, pending = state['cursor'], state['digests'], state['pending']
    # The readback proof lives in the local checkpoint, never in OpenSearch.
    # Persist a batch's exact rows before any create; discard those rows only
    # after verification, retaining just the hashes for subsequent replays.
    while cursor < len(rows):
        if not pending:
            end = min(cursor + batch_size, len(rows))
            for ident in ids[cursor:end]:
                if _read(authority, ident) is not None:
                    raise MigrationRefused('destination readback mismatch: record has no prepared import row')
            pending = [_new_row(authority, item) for item in rows[cursor:end]]
            digests.extend(_row_digest(ids[i], row) for i, row in enumerate(pending, cursor))
            _save(checkpoint, {**binding, 'cursor': cursor, 'digests': digests, 'pending': pending})
        for i, row in enumerate(pending, cursor):
            ident = ids[i]
            current = _read(authority, ident)
            if current is None:
                try:
                    authority._write(ident, row)
                except WriteConflict:
                    pass  # Accept only if the confirmed _source matches our local plan.
                current = _read(authority, ident)
            if _row_digest(ident, current) != digests[i]:
                raise MigrationRefused('destination readback mismatch')
        cursor += len(pending)
        pending = []
        _save(checkpoint, {**binding, 'cursor': cursor, 'digests': digests, 'pending': pending})

    for ident, digest in zip(ids, digests, strict=True):
        if _row_digest(ident, _read(authority, ident)) != digest:
            raise MigrationRefused('destination final readback mismatch')
    remote_count = _count(authority)
    if remote_count != len(rows):
        raise MigrationRefused('destination count does not match source scope')
    return {**report, 'status': 'verified', 'verified_count': len(rows), 'remote_count': remote_count, 'cursor': cursor}


def import_current_records(source_path, authority, *, checkpoint_path, dry_run=False, batch_size=100):
    """Import active, unlinked fact roots and their validity intervals only.

    Correction edges and all other unrepresented state are refused; this is
    not a history migration or cutover. The private checkpoint is required for
    replay. Older checkpoints lack independent vector evidence and are refused,
    not upgraded in place.
    """
    if not isinstance(authority, OpenSearchAuthority):
        raise MigrationRefused('an OpenSearch authority is required')
    if type(batch_size) is not int or not 1 <= batch_size <= 1000:
        raise MigrationRefused('invalid migration batch size')
    source = Path(source_path).resolve()
    checkpoint = Path(checkpoint_path).resolve()
    protected = [source, *(Path(str(source) + suffix) for suffix in ('-wal', '-shm', '-journal'))]
    if checkpoint in protected or any(p.exists() and checkpoint.exists() and checkpoint.samefile(p) for p in protected):
        raise MigrationRefused('checkpoint must not alias the source database or its sidecars')
    db, identity, rows, source_digest = _source(source, authority.namespace, authority.workspace)
    try:
        result = _import(authority, identity, rows, source_digest, checkpoint, dry_run, batch_size)
        if not dry_run:
            readback, current_identity, _, current_digest = _source(source, authority.namespace, authority.workspace)
            try:
                if (current_identity, current_digest) != (identity, source_digest):
                    raise MigrationRefused('SQLite source changed during import')
            finally:
                readback.close()
        return result
    finally:
        db.close()
