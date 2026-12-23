"""Import verified SQLite facts and linear correction chains into an existing authority.

This is not a cutover or full migration. The operator must fence source and
 destination writers, run just one importer, and retain the private checkpoint.
"""
import hashlib
import json
import os
import re
from functools import partial
from pathlib import Path

from palimpsest.domains.vectors.native_search_backends import WriteConflict
from palimpsest.domains.opensearch.authority import _MAX_HISTORY_BYTES, OpenSearchAuthority
from palimpsest.domains.opensearch.search_envelope import complete_search_execution
from .sqlite_authority_source import digest as _digest
from .sqlite_authority_source import event_id, inspect_snapshot
from .sqlite_opensearch_migration import (
    MigrationRefused,
    _source,
    _write_checkpoint,
    deterministic_id,
)


def _row_digest(ident, row):
    return _digest(['sqlite-authority-import-row-v2', ident, row])


def _history(chain, events):
    history = [dict(revision=i, updated_at=row['created_at'], content=row['content'],
                    source=row['source'], category=row['category']) for i, row in enumerate(chain[:-1], 1)]
    temporal = [dict(revision=i, valid_from=row['t_valid'], valid_to=row['t_invalid'])
                for i, row in enumerate(chain[:-1], 1)]
    lineage = [dict(event_id=event_id(event['event_id']), old_revision=i, new_revision=i + 1,
                    actor=event['actor'], request_id=event['request_id'],
                    request_digest=_digest(['sqlite-correction-event-v1', event]),
                    effective_at=event['effective_at'], created_at=event['created_at'],
                    old_source=event['old_source'], source_ref=event['source_ref'],
                    old_content_sha256=event['old_content_sha256'], new_content_sha256=event['new_content_sha256'])
               for i, event in enumerate(events, 1)]
    return history, temporal, lineage


def _new_row(authority, ident, chain, events, history, temporal, lineage):
    leaf = chain[-1]
    if events:
        digest = _digest(['sqlite-authority-import-chain-v1', ident, chain, events])
    else:
        digest = _digest(['sqlite-authority-import-v1', {'source_record_id': leaf['id'], **leaf}])
    row = authority._active(leaf['content'], leaf['source'], leaf['category'], len(chain), digest,
                            history, valid_from=leaf['t_valid'], valid_to=leaf['t_invalid'])
    row.update(updated_at=leaf['created_at'], valid_from=leaf['t_valid'])
    if events:
        row['temporal_history'] = [{**interval, 'vector': authority._vector(prior['content'])}
                                   for interval, prior in zip(temporal, chain[:-1], strict=True)]

        row['correction_events'] = lineage
    return row


def _read(authority, ident):
    authority.verify()
    doc = authority._read(ident)
    return None if doc is None else doc['_source']


def _require_complete_shards(response, operation):
    shards = response.get('_shards') if isinstance(response, dict) else None
    if not isinstance(shards, dict):
        raise MigrationRefused(f'authority {operation} was incomplete')
    total, successful, failed = (shards.get(key) for key in ('total', 'successful', 'failed'))
    # Broadcast refresh responses can omit skipped; search-based counts cannot.
    skipped = shards.get('skipped', 0 if operation == 'refresh' else None)
    if (type(total) is not int or total <= 0
            or type(successful) is not int or successful != total
            or type(failed) is not int or failed != 0
            or type(skipped) is not int or skipped != 0
            or 'failures' in shards or 'error' in response):
        raise MigrationRefused(f'authority {operation} was incomplete')


def _refresh(authority):
    authority.verify()
    response = authority.backend._request('POST', '/_refresh')
    _require_complete_shards(response, 'refresh')
    authority.verify()


def _count(authority):
    authority.verify()
    response = authority.backend._request(
        'GET', '/_search?allow_partial_search_results=false&search_pipeline=_none&preference=_primary',
        {'size': 0, 'track_total_hits': True, '_source': False, 'query': {'match_all': {}}},
    )
    if not complete_search_execution(response) or response['_shards']['skipped'] != 0:
        raise MigrationRefused('authority count was incomplete')
    hits = response.get('hits')
    total = hits.get('total') if isinstance(hits, dict) else None
    count = total.get('value') if isinstance(total, dict) else None
    if (not isinstance(total, dict) or total.get('relation') != 'eq' or hits.get('hits') != []
            or type(count) is not int or count < 0):
        raise MigrationRefused('authority count was incomplete')
    authority.verify()
    return count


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


def _reconcile_range(authority, ids, cursor, digests):
    """Check all planned IDs before extending a saved import."""
    present = 0
    for i, ident in enumerate(ids):
        current = _read(authority, ident)
        if i < cursor:
            if current is None or _row_digest(ident, current) != digests[i]:
                raise MigrationRefused('destination checkpoint prefix readback mismatch')
        elif current is not None:
            if i >= len(digests):
                raise MigrationRefused('destination readback mismatch: record has no prepared import row')
            if _row_digest(ident, current) != digests[i]:
                raise MigrationRefused('destination pending readback mismatch')
        present += current is not None
    return present


def _import(authority, identity, snapshot, source_digest, checkpoint, dry_run, batch_size, reviewed_plan=None):
    namespace, workspace = authority.namespace, authority.workspace
    ids, histories, lineage = [], [], {}
    for chain, events in snapshot.chains:
        ident = deterministic_id(identity['database_id'], namespace, workspace, chain[0]['id'])
        ids.append(ident)
        history, temporal, native_events = _history(chain, events)
        if authority._historical_lexical:
            for item, prior in zip(temporal, chain[:-1], strict=True):
                item.update(authority._historical_lexical_fields(item, prior))
        histories.append((history, temporal, native_events))
        if events:
            # Bound the native payload before *any* writes, including on dry run.
            # Allow 24 bytes per JSON float plus a comma/space per dimension.
            payload_size = len(json.dumps([history, temporal, native_events], ensure_ascii=False).encode())
            if payload_size + len(temporal) * (len(', "vector": []') + 26 * authority.backend.dimension) > _MAX_HISTORY_BYTES:
                raise MigrationRefused('source correction history exceeds native capacity')
            lineage[ident] = {'revision_ids': [item['id'] for item in chain],
                              'event_ids': [event['event_id'] for event in events],
                              'policy_version': events[0]['policy_version']}
    count = len(ids)
    revision_count = sum(len(chain) for chain, _ in snapshot.chains)

    authority.verify()
    cluster, index_uuid = authority._pin
    scope = {'namespace': namespace, 'workspace': workspace}
    destination = {'cluster_uuid': cluster, 'index_uuid': index_uuid, 'index': authority.backend.index,
                   **scope, 'model': authority.model, 'dimension': authority.backend.dimension,
                   'contract': 'authority-fact-chain-v1' if lineage else 'authority-current-fact-v2'}
    binding = {'format': 'palimpsest-sqlite-authority-chain-v1' if lineage else 'palimpsest-sqlite-authority-current-v2',
               'source': identity, 'source_digest': source_digest, **scope, 'destination': destination, 'planned_count': count}
    if lineage:
        binding['lineage'] = lineage
    plan_id = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if reviewed_plan is not None and reviewed_plan != plan_id:
        raise MigrationRefused('reviewed plan does not match current migration')
    fresh = not checkpoint.exists()
    state = _load(checkpoint, binding, ids)
    # The operator must stop and drain writers. Refresh makes earlier writes visible;
    # neither refresh nor count prevents subsequent writes.
    if fresh:
        if not dry_run:
            _refresh(authority)
        if _count(authority) != 0:
            qualification = ' (search-visible documents found)' if dry_run else ''
            raise MigrationRefused(f'destination must be empty before starting a fresh import{qualification}')
    report = {'plan_id': plan_id, 'planned_count': count, 'planned_revision_count': revision_count, 'source_digest': source_digest,
              'destination': destination, 'scope': scope, 'source_only_cleanup_count': snapshot.cleanup_count}
    cursor, digests, pending = state['cursor'], state['digests'], state['pending']
    # Completed applies already do exact final readback. Before filling holes,
    # reconcile planned IDs and account for every document in the fenced index.
    preflight = {'destination_preflight': 'search_visible_empty_only'}
    if not fresh and (dry_run or cursor < count):
        present = _reconcile_range(authority, ids, cursor, digests)
        preflight = {'destination_preflight': 'planned_range_reconciled', 'reconciled_present_count': present}
        if not dry_run:
            _refresh(authority)
            if _count(authority) != present:
                raise MigrationRefused('destination count does not match reconciled import rows')
    if dry_run:
        return {**report, **preflight, 'status': 'dry_run', 'verified_count': 0, 'verified_revision_count': 0}
    if fresh:
        _save(checkpoint, state)

    # The readback proof lives in the local checkpoint, never in OpenSearch.
    # Persist a batch's exact rows before any create; discard those rows only
    # after verification, retaining just the hashes for subsequent replays.
    while cursor < count:
        if not pending:
            end = min(cursor + batch_size, count)
            for ident in ids[cursor:end]:
                if _read(authority, ident) is not None:
                    raise MigrationRefused('destination readback mismatch: record has no prepared import row')
            pending = [_new_row(authority, ids[i], *snapshot.chains[i], *histories[i]) for i in range(cursor, end)]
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
    # Planned-ID readback is realtime but cannot see unrelated IDs. Refresh
    # before the final count, even when replaying a completed checkpoint.
    _refresh(authority)
    remote_count = _count(authority)
    if remote_count != count:
        raise MigrationRefused('destination count does not match source scope')
    return {**report, 'status': 'verified', 'verified_count': count, 'verified_revision_count': revision_count,
            'remote_count': remote_count, 'cursor': cursor}


def import_current_records(source_path, authority, *, checkpoint_path, dry_run=False, batch_size=100,
                           allow_source_vector_cleanup=False, reviewed_plan=None):
    """Import a bounded fact subset into a dedicated native authority index.

    A verified linear chain becomes one document keyed by its SQLite root,
    with revision snapshots, validity intervals, vectors, and correction events.
    The private checkpoint maps SQLite fact/event IDs to native revisions and
    is required for replay. SQLite request receipts are not native retries.
    Unsupported state is refused. The opt-in leaves only eligible pending
    SQLite vector cleanup work intact on the source and reports its count;
    it does not discharge that work or authorize retiring the source.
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
    if type(allow_source_vector_cleanup) is not bool:
        raise MigrationRefused('invalid source vector cleanup option')
    inspect = partial(inspect_snapshot, allow_source_vector_cleanup=allow_source_vector_cleanup)
    db, identity, snapshot, source_digest = _source(source, authority.namespace, authority.workspace, inspect=inspect)
    try:
        result = _import(authority, identity, snapshot, source_digest, checkpoint, dry_run, batch_size, reviewed_plan)
        if not dry_run:
            try:
                readback, current_identity, _, current_digest = _source(
                    source, authority.namespace, authority.workspace, inspect=inspect)
            except MigrationRefused as exc:
                raise MigrationRefused('SQLite source changed during import or could not be reverified') from exc
            try:
                if (current_identity, current_digest) != (identity, source_digest):
                    raise MigrationRefused('SQLite source changed during import')
            finally:
                readback.close()
        return result
    finally:
        db.close()
