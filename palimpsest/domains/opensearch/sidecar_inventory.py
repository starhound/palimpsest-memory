"""Coordinated cross-sidecar recovery by authentic readback, not declarations.

The staged cutover in :mod:`palimpsest.opensearch_sidecar_recovery` binds
caller-declared identities and a caller-written manifest. This module is the
inventory and classification lane that must run first: it receives the real
backends, reads every sidecar index back from the cluster, verifies the concrete
cluster UUID, index UUID, scope, schema generation and row count/hash, and only
then classifies the sidecar into exactly one recovery kind.

Nothing is inferred from ``_meta``: pins come from the cluster root response and
from the index's own settings UUID. A declared pin that the backend did not
observe is a refusal, never a silent repair or rebind. OpenSearch has no
cross-index transaction, so a caller that claims one is refused.

Every write is sidecar-specific and keeps the existing contracts:

* receipts go through :mod:`palimpsest.opensearch_attribution_recovery`;
* credentials are reissued through an explicit registry rotation, never copied;
* audit is append-preserving verification plus one genesis link, never copied;
* BSC and documents go through their own verified rebuild/sync paths.

A recovery that cannot be proven for a sidecar is refused with the per-sidecar
verdict attached. Partial recovery reports per-sidecar source/target/written
counts and leaves the source digest untouched.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re

CONTRACT_VERSION = 'opensearch-sidecar-inventory-v1'
HANDLE_CONTRACT = 'opensearch-sealed-handle-v1'
MIGRATION_CONTRACT = 'opensearch-sealed-handle-migration-v1'

SIDECARS = ('authority', 'receipts', 'bsc', 'credentials', 'audit', 'documents')
CLASSIFICATIONS = (
    'same_cluster_replacement', 'same_cluster_snapshot_restore',
    'cross_cluster_snapshot_restore', 'copied_rows', 'handle_replay',
    'writable_recovery',
)
WRITABLE_CONTRACTS = {
    'receipts': 'palimpsest.opensearch_attribution_recovery',
    'credentials': 'explicit-registry-rotation-reissue',
    'audit': 'append-preserving-genesis-verification',
    'bsc': 'palimpsest.opensearch_hms.OpenSearchBSC.write',
    'documents': 'palimpsest.opensearch_document_sync.OpenSearchDocumentSync.sync',
}
ADAPTER_KEYS = {
    'receipts': ('recovery', 'live', 'inventory', 'target_receipts'),
    'credentials': ('source', 'target'),
    'audit': ('source', 'target'),
    'bsc': ('authority', 'target'),
    'documents': ('target', 'items', 'principal'),
}
LIFETIMES = ('ephemeral', 'cutover', 'permanent')
MAX_ROWS = 1000

_REQUIRED = frozenset({
    'sidecar', 'source_index', 'target_index', 'source_pin', 'target_pin', 'scope',
    'schema_generation', 'expected_source_rows', 'expected_lifetime', 'quiescence',
    'mechanism',
})
_OPTIONAL = frozenset({'snapshot', 'handles', 'migration'})
_ATOMICITY = frozenset({'cross_index_atomicity', 'atomic', 'atomicity', 'transaction',
                        'cross_index_transaction', 'multi_index_transaction'})
_OPAQUE = re.compile(r'[A-Za-z0-9_.:-]{1,256}\Z')
_INDEX = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}\Z')
_SNAPSHOT = re.compile(r'[A-Za-z0-9_.-]{1,128}\Z')
_HEX = frozenset('0123456789abcdef')
_NO_SAFE_AUTHORITY_WRITABLE = (
    'authority has no safe writable recovery contract: memory rows and correction '
    'history are recovered only by verified snapshot restore or a verified row copy'
)


class SidecarInventoryRefused(ValueError):
    """A descriptor, identity, scope, row set or contract cannot be proven."""

    def __init__(self, reason, report=None):
        self.report = report
        super().__init__(reason)


class SidecarInventoryIncomplete(RuntimeError):
    """Some sidecars were applied; retry the same plan with the returned receipt."""

    def __init__(self, receipt):
        self.receipt = receipt
        super().__init__('sidecar inventory recovery incomplete; retry the same plan')


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'),
                      allow_nan=False)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode('utf-8')).hexdigest()


def _text(value, name, limit=256):
    if (not isinstance(value, str) or not value or len(value) > limit or '\x00' in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise SidecarInventoryRefused(f'invalid {name}')
    return value


def _index_name(value, name):
    if not isinstance(value, str) or _INDEX.fullmatch(value) is None:
        raise SidecarInventoryRefused(f'{name} is not a concrete index name')
    return value


def _pin(value, name):
    if (type(value) not in (tuple, list) or len(value) != 2
            or any(not isinstance(item, str) or _OPAQUE.fullmatch(item) is None
                   or item == '_na_' for item in value)):
        raise SidecarInventoryRefused(f'{name} is not a valid cluster/index pin')
    return [value[0], value[1]]


def _hex64(value, name):
    if (not isinstance(value, str) or len(value) != 64
            or any(char not in _HEX for char in value)):
        raise SidecarInventoryRefused(f'{name} is not a lowercase sha256 digest')
    return value


def _scope(value):
    if not isinstance(value, dict) or set(value) != {'namespace', 'workspace'}:
        raise SidecarInventoryRefused('recovery scope is incomplete')
    return {'namespace': _text(value['namespace'], 'namespace', 128),
            'workspace': _text(value['workspace'], 'workspace', 128)}


def _fence(value):
    if (value is None or not callable(getattr(value, 'assert_held', None))
            or not isinstance(getattr(value, 'token', None), str)
            or not value.token or len(value.token) > 256):
        raise SidecarInventoryRefused('an explicit writer fence is required')
    return value


def _key(value):
    if not isinstance(value, (bytes, bytearray)) or not 16 <= len(value) <= 64:
        raise SidecarInventoryRefused('handle verification key is missing or out of bounds')
    return bytes(value)


def _descriptors(value):
    if not isinstance(value, list):
        raise SidecarInventoryRefused('recovery descriptors must be a list')
    seen, prepared = set(), []
    for item in value:
        if not isinstance(item, dict):
            raise SidecarInventoryRefused('recovery descriptor is not an object')
        sidecar = item.get('sidecar')
        if sidecar not in SIDECARS:
            raise SidecarInventoryRefused('recovery descriptor names an unknown sidecar')
        atomic = set(item) & _ATOMICITY
        if atomic:
            raise SidecarInventoryRefused(
                'a claimed cross-index atomicity transaction is refused: '
                + sidecar + ':' + ','.join(sorted(atomic)))
        extra = set(item) - _REQUIRED - _OPTIONAL
        if extra:
            raise SidecarInventoryRefused(
                f'{sidecar} descriptor has an unsupported field: {sorted(extra)[0]}')
        missing = _REQUIRED - set(item)
        if missing:
            raise SidecarInventoryRefused(
                f'{sidecar} descriptor is incomplete: {sorted(missing)[0]}')
        if sidecar in seen:
            raise SidecarInventoryRefused(f'duplicate sidecar descriptor: {sidecar}')
        seen.add(sidecar)
        rows = item.get('expected_source_rows')
        if not isinstance(rows, dict) or set(rows) != {'count', 'sha256'}:
            raise SidecarInventoryRefused(f'{sidecar} expected_source_rows is invalid')
        if type(rows['count']) is not int or not 0 <= rows['count'] <= MAX_ROWS:
            raise SidecarInventoryRefused(f'{sidecar} expected row count is out of bounds')
        mechanism = item.get('mechanism')
        if mechanism not in CLASSIFICATIONS:
            raise SidecarInventoryRefused(f'{sidecar} mechanism is not a recovery classification')
        lifetime = item.get('expected_lifetime')
        if lifetime not in LIFETIMES:
            raise SidecarInventoryRefused(f'{sidecar} expected_lifetime is invalid')
        snapshot = item.get('snapshot')
        if snapshot is not None:
            if not isinstance(snapshot, dict) or set(snapshot) != {'repository', 'name'}:
                raise SidecarInventoryRefused(f'{sidecar} snapshot descriptor is invalid')
            if (not isinstance(snapshot['repository'], str)
                    or _SNAPSHOT.fullmatch(snapshot['repository']) is None
                    or not isinstance(snapshot['name'], str)
                    or _SNAPSHOT.fullmatch(snapshot['name']) is None):
                raise SidecarInventoryRefused(f'{sidecar} snapshot descriptor is invalid')
        handles = item.get('handles')
        if handles is not None:
            if not isinstance(handles, list) or not 1 <= len(handles) <= MAX_ROWS:
                raise SidecarInventoryRefused(f'{sidecar} handle inventory is empty or out of bounds')
            prepared_handles, ids = [], set()
            for handle in handles:
                if not isinstance(handle, dict) or set(handle) != {'id', 'seal'}:
                    raise SidecarInventoryRefused(f'{sidecar} handle inventory is invalid')
                ident = _text(handle['id'], 'handle id', 128)
                if ident in ids:
                    raise SidecarInventoryRefused(f'{sidecar} handle inventory repeats a handle')
                ids.add(ident)
                prepared_handles.append({'id': ident,
                                         'seal': _hex64(handle['seal'], 'handle seal')})
        if snapshot is not None and mechanism not in (
                'same_cluster_snapshot_restore', 'cross_cluster_snapshot_restore'):
            raise SidecarInventoryRefused(
                f'{sidecar} snapshot evidence is not valid for {mechanism}')
        if (handles is not None or item.get('migration') is not None) and (
                mechanism != 'handle_replay'):
            raise SidecarInventoryRefused(
                f'{sidecar} handle inventory or migration is not valid for {mechanism}')
        prepared.append({
            'sidecar': sidecar,
            'source_index': _index_name(item['source_index'], f'{sidecar} source index'),
            'target_index': _index_name(item['target_index'], f'{sidecar} target index'),
            'source_pin': _pin(item['source_pin'], f'{sidecar} source pin'),
            'target_pin': _pin(item['target_pin'], f'{sidecar} target pin'),
            'scope': _scope(item['scope']),
            'schema_generation': _text(item['schema_generation'], f'{sidecar} schema generation',
                                       128),
            'expected_source_rows': {'count': rows['count'],
                                     'sha256': _hex64(rows['sha256'],
                                                      f'{sidecar} expected row sha256')},
            'expected_lifetime': lifetime,
            'quiescence': item['quiescence'],
            'mechanism': mechanism,
            'snapshot': snapshot,
            'handles': prepared_handles if handles is not None else None,
            'migration': item.get('migration'),
        })
    missing = [sidecar for sidecar in SIDECARS if sidecar not in seen]
    if missing:
        raise SidecarInventoryRefused('missing sidecar descriptor: ' + missing[0])
    prepared.sort(key=lambda item: SIDECARS.index(item['sidecar']))
    return prepared


def _backends(value):
    if not isinstance(value, dict) or set(value) != set(SIDECARS):
        raise SidecarInventoryRefused('recovery backends must cover the complete sidecar set')
    prepared = {}
    for sidecar in SIDECARS:
        entry = value[sidecar]
        if not isinstance(entry, dict) or set(entry) != {'source', 'target'}:
            raise SidecarInventoryRefused(f'{sidecar} backends must name one source and one target')
        if any(not callable(getattr(entry[role], '_request', None))
               for role in ('source', 'target')):
            raise SidecarInventoryRefused(f'{sidecar} backend is not an OpenSearch backend')
        prepared[sidecar] = entry
    return prepared


def _cluster_root(backend, name):
    root = backend._request('GET', '/', root=True)
    version = root.get('version') if isinstance(root, dict) else None
    cluster_uuid = root.get('cluster_uuid') if isinstance(root, dict) else None
    if (not isinstance(root, dict) or not isinstance(version, dict)
            or version.get('distribution') != 'opensearch'
            or not isinstance(cluster_uuid, str) or _OPAQUE.fullmatch(cluster_uuid) is None
            or cluster_uuid == '_na_'):
        raise SidecarInventoryRefused(f'{name} cluster identity is not verifiable')
    return cluster_uuid


def _documents(backend, index, scope):
    """Read every row for the exact scope; content never leaves this module."""
    result = backend._request('POST', '/_search', {
        'size': MAX_ROWS,
        'track_total_hits': True,
        'query': {'bool': {'filter': [
            {'term': {'namespace': scope['namespace']}},
            {'term': {'workspace': scope['workspace']}}]}},
    })
    if not isinstance(result, dict) or result.get('timed_out') is not False:
        raise SidecarInventoryRefused(f'{index} row readback is not exact')
    hits = result.get('hits')
    if not isinstance(hits, dict) or not isinstance(hits.get('hits'), list):
        raise SidecarInventoryRefused(f'{index} row readback is malformed')
    total = hits.get('total')
    value = total.get('value') if isinstance(total, dict) else total
    relation = total.get('relation') if isinstance(total, dict) else 'eq'
    if relation != 'eq' or type(value) is not int:
        raise SidecarInventoryRefused(f'{index} row readback is not an exact count')
    if value > MAX_ROWS or value != len(hits['hits']):
        raise SidecarInventoryRefused(f'{index} row readback is truncated or inexact')
    rows, ids = [], set()
    for hit in hits['hits']:
        if not isinstance(hit, dict) or hit.get('_index') != index:
            raise SidecarInventoryRefused(f'{index} row readback returned a foreign index')
        ident = hit.get('_id')
        source = hit.get('_source')
        if not isinstance(ident, str) or not ident or not isinstance(source, dict):
            raise SidecarInventoryRefused(f'{index} row readback is malformed')
        if ident in ids:
            raise SidecarInventoryRefused(f'{index} row readback repeats a document id')
        ids.add(ident)
        if any(source.get(key) != scope[key] for key in ('namespace', 'workspace')):
            raise SidecarInventoryRefused(f'{index} row readback leaves the declared scope')
        rows.append((ident, source))
    return rows


def _readback(backend, index, scope, *, sidecar, role):
    if getattr(backend, 'index', None) != index:
        raise SidecarInventoryRefused(
            f'{sidecar} {role} backend does not target the declared concrete index {index}')
    result = backend._request('GET', '', allow_not_found=True)
    if not isinstance(result, dict) or result.get('status') == 404:
        raise SidecarInventoryRefused(f'{sidecar} {role} index is missing: {index}')
    if set(result) != {index}:
        raise SidecarInventoryRefused(
            f'{sidecar} {role} readback is not the exact concrete index {index}')
    entry = result[index]
    if not isinstance(entry, dict):
        raise SidecarInventoryRefused(f'{sidecar} {role} index readback is malformed')
    if entry.get('aliases') != {}:
        raise SidecarInventoryRefused(f'{sidecar} {role} index resolves through an alias')
    index_settings = entry.get('settings')
    settings = index_settings.get('index') if isinstance(index_settings, dict) else None
    index_uuid = settings.get('uuid') if isinstance(settings, dict) else None
    if not isinstance(index_uuid, str) or _OPAQUE.fullmatch(index_uuid) is None:
        raise SidecarInventoryRefused(f'{sidecar} {role} index uuid is not verifiable')
    mapping = entry.get('mappings')
    meta = mapping.get('_meta') if isinstance(mapping, dict) else None
    if not isinstance(meta, dict):
        raise SidecarInventoryRefused(f'{sidecar} {role} index has no verified mapping metadata')
    properties = mapping.get('properties') if isinstance(mapping, dict) else None
    if (not isinstance(properties, dict) or 'namespace' not in properties
            or 'workspace' not in properties):
        raise SidecarInventoryRefused(
            f'{sidecar} {role} index scope fields are not verifiable')
    observed_scope = {key: meta.get(key) for key in ('namespace', 'workspace')}
    cluster_uuid = _cluster_root(backend, f'{sidecar} {role}')
    rows = _documents(backend, index, scope)
    return {
        'index': index,
        'cluster_uuid': cluster_uuid,
        'index_uuid': index_uuid,
        'pin': [cluster_uuid, index_uuid],
        'schema_generation': meta.get('schema'),
        'scope': observed_scope,
        'count': len(rows),
        'sha256': _digest(sorted([[ident, _digest(source)] for ident, source in rows])),
        '_rows': rows,
    }


def _public(readback):
    return {key: value for key, value in readback.items() if key != '_rows'}


def _verify_identity(descriptor, source, target, scope):
    sidecar = descriptor['sidecar']
    for role, observed in (('source', source), ('target', target)):
        declared = descriptor[role + '_pin']
        if declared[0] != observed['cluster_uuid']:
            raise SidecarInventoryRefused(
                f'{sidecar} {role} cluster uuid {declared[0]!r} was not observed; '
                f'backend reports {observed["cluster_uuid"]!r}')
        if declared[1] != observed['index_uuid']:
            raise SidecarInventoryRefused(
                f'{sidecar} {role} index uuid {declared[1]!r} was not observed; '
                f'backend reports {observed["index_uuid"]!r}')
        if observed['scope'] != scope:
            raise SidecarInventoryRefused(
                f'{sidecar} {role} scope differs from the declared recovery scope')
        if observed['schema_generation'] != descriptor['schema_generation']:
            raise SidecarInventoryRefused(
                f'{sidecar} {role} schema generation {observed["schema_generation"]!r} '
                f'does not match {descriptor["schema_generation"]!r}')
    if source['pin'] == target['pin']:
        raise SidecarInventoryRefused(
            f'{sidecar} source and target resolve to the same concrete index or cluster')
    expected = descriptor['expected_source_rows']
    if source['count'] != expected['count']:
        raise SidecarInventoryRefused(
            f'{sidecar} source row count {source["count"]} does not match the declared {expected["count"]}')
    if source['sha256'] != expected['sha256']:
        raise SidecarInventoryRefused(
            f'{sidecar} source row sha256 {source["sha256"]} does not match the declared '
            f'{expected["sha256"]}')


def _snapshot_evidence(descriptor, backend, sidecar):
    snapshot = descriptor['snapshot']
    path = '/_snapshot/%s/%s' % (snapshot['repository'], snapshot['name'])
    result = backend._request('GET', path, root=True, allow_not_found=True)
    if not isinstance(result, dict) or result.get('status') == 404:
        raise SidecarInventoryRefused(
            f'{sidecar} snapshot {snapshot["repository"]}/{snapshot["name"]} is missing from '
            'the target cluster')
    snapshots = result.get('snapshots')
    if not isinstance(snapshots, list) or len(snapshots) != 1 or not isinstance(snapshots[0], dict):
        raise SidecarInventoryRefused(f'{sidecar} snapshot readback is malformed')
    observed = snapshots[0]
    if observed.get('snapshot') not in (snapshot['name'], None):
        raise SidecarInventoryRefused(f'{sidecar} snapshot readback names another snapshot')
    if observed.get('state') != 'SUCCESS':
        raise SidecarInventoryRefused(
            f'{sidecar} snapshot state {observed.get("state")!r} is not complete')
    indices = observed.get('indices')
    if not isinstance(indices, list) or descriptor['source_index'] not in indices:
        raise SidecarInventoryRefused(
            f'{sidecar} snapshot does not contain the declared source index '
            f'{descriptor["source_index"]}')
    return {'repository': snapshot['repository'], 'name': snapshot['name'],
            'state': 'SUCCESS', 'indices': sorted(str(item) for item in indices)}


def _quiescence(descriptor, fence, action):
    sidecar = descriptor['sidecar']
    declared = descriptor['quiescence']
    if not isinstance(declared, dict) or not declared:
        raise SidecarInventoryRefused(f'{sidecar} quiescence evidence is missing')
    kind = declared.get('kind')
    if kind == 'fence':
        if set(declared) != {'kind', 'token'}:
            raise SidecarInventoryRefused(f'{sidecar} fence evidence is malformed')
        token = _text(declared.get('token'), f'{sidecar} fence token', 256)
        if token != fence.token:
            raise SidecarInventoryRefused(
                f'{sidecar} fence token differs from the held writer fence')
        return ({'kind': 'fence', 'token': token},
                ['writer fence token matches the held fence and assert_held() passed'],
                ['the fence is honoured only if every writer respects the same token'])
    if kind == 'observed_no_writes':
        if set(declared) != {'kind', 'window_seconds', 'write_count'}:
            raise SidecarInventoryRefused(f'{sidecar} observed quiescence evidence is malformed')
        window = declared.get('window_seconds')
        if type(window) is not int or not 0 <= window <= 86400:
            raise SidecarInventoryRefused(f'{sidecar} observed quiescence window is invalid')
        if declared.get('write_count') != 0:
            raise SidecarInventoryRefused(
                f'{sidecar} writes were observed during the quiescence window; refusing to copy')
        if action in ('copy', 'writable'):
            raise SidecarInventoryRefused(
                f'{sidecar} observed_no_writes is not a fence for a writable recovery')
        return ({'kind': 'observed_no_writes', 'window_seconds': window, 'write_count': 0},
                [f'no writes observed during a {window}s window'],
                ['no writer is fenced; writes may resume at any time'])
    raise SidecarInventoryRefused(f'{sidecar} quiescence evidence kind is unsupported')


def _verify_adapter(descriptor, recovery):
    sidecar = descriptor['sidecar']
    keys = ADAPTER_KEYS[sidecar]
    adapter = recovery.get(sidecar) if isinstance(recovery, dict) else None
    if not isinstance(adapter, dict) or set(adapter) != set(keys):
        raise SidecarInventoryRefused(
            f'{sidecar} writable recovery requires an explicit adapter with {",".join(keys)}')
    for role, declared in (('source', descriptor['source_pin']),
                           ('target', descriptor['target_pin'])):
        service = adapter.get(role)
        if service is None:
            continue
        verify = getattr(service, 'verify', None)
        if callable(verify):
            try:
                verify()
            except SidecarInventoryRefused:
                raise
            except Exception:
                raise SidecarInventoryRefused(
                    f'{sidecar} {role} adapter verification failed') from None
        observed = getattr(service, '_pin', None)
        if observed is not None and list(observed) != declared:
            raise SidecarInventoryRefused(
                f'{sidecar} {role} adapter pin does not match the verified descriptor')
    if sidecar in ('bsc', 'documents'):
        target = adapter['target']
        backend = getattr(target, 'backend', None)
        if backend is not None and getattr(backend, 'index', None) != descriptor['target_index']:
            raise SidecarInventoryRefused(
                f'{sidecar} target service does not target the declared concrete index')


def _classify(descriptor, source, target, *, backends, fence, handle_key):
    sidecar = descriptor['sidecar']
    mechanism = descriptor['mechanism']
    same_cluster = source['cluster_uuid'] == target['cluster_uuid']
    proven = [
        'cluster and index UUIDs observed from the backend, never from _meta',
        'scope and schema generation verified by exact concrete index readback',
        f'source rows read back exactly: {source["count"]} rows, sha256 {source["sha256"]}',
    ]
    unproven = ['no cross-index atomicity: each sidecar is recovered and verified independently']
    snapshot = None

    if mechanism in ('copied_rows', 'same_cluster_replacement'):
        if descriptor.get('snapshot') is not None:
            raise SidecarInventoryRefused(f'{sidecar} {mechanism} must not declare a snapshot')
        if mechanism == 'same_cluster_replacement':
            if not same_cluster:
                raise SidecarInventoryRefused(
                    f'{sidecar} same_cluster_replacement requires one cluster uuid; '
                    'the backend reports two')
            proven.append('source and target are distinct concrete indexes on one verified cluster uuid')
        if target['count'] and target['sha256'] != source['sha256']:
            raise SidecarInventoryRefused(
                f'{sidecar} copied-row divergence: target rows differ from the source readback '
                f'({target["count"]} target rows, sha256 {target["sha256"]})')
        if target['count']:
            proven.append('target rows are exactly equal to the source readback')
            action = 'none'
        else:
            proven.append('target index is empty and ready for the verified row copy')
            action = 'copy'
        return mechanism, action, proven, unproven, snapshot

    if mechanism in ('same_cluster_snapshot_restore', 'cross_cluster_snapshot_restore'):
        if descriptor.get('snapshot') is None:
            raise SidecarInventoryRefused(f'{sidecar} {mechanism} requires an explicit snapshot')
        if mechanism == 'same_cluster_snapshot_restore' and not same_cluster:
            raise SidecarInventoryRefused(
                f'{sidecar} same_cluster_snapshot_restore requires the same cluster uuid; '
                'the backend reports distinct clusters')
        if mechanism == 'cross_cluster_snapshot_restore' and same_cluster:
            raise SidecarInventoryRefused(
                f'{sidecar} cross_cluster_snapshot_restore requires distinct cluster uuids; '
                'the backend reports one cluster')
        snapshot = _snapshot_evidence(descriptor, backends[sidecar]['target'], sidecar)
        proven.append('snapshot metadata read back from the target cluster: state SUCCESS and '
                      'the source index is listed')
        if mechanism == 'cross_cluster_snapshot_restore':
            proven.append('distinct cluster uuids observed for source and target')
        if target['count'] == 0:
            raise SidecarInventoryRefused(
                f'{sidecar} restored target index is empty; a snapshot restore must produce rows')
        if target['sha256'] != source['sha256']:
            raise SidecarInventoryRefused(
                f'{sidecar} restored rows diverge from the source readback')
        proven.append('target content parity is proven by digest against the source readback')
        unproven.append('the transport that produced the target index is not recorded by '
                        'OpenSearch; only content parity is proven')
        return mechanism, 'none', proven, unproven, snapshot

    if mechanism == 'handle_replay':
        if sidecar != 'receipts':
            raise SidecarInventoryRefused(f'{sidecar} handle_replay is only defined for receipts')
        if handle_key is None:
            raise SidecarInventoryRefused(
                'handle replay requires the explicit handle verification key')
        handles = descriptor.get('handles') or []
        if not handles:
            raise SidecarInventoryRefused('handle replay requires an explicit handle inventory')
        for handle in handles:
            expected = seal_handle(handle_key, handle_id=handle['id'],
                                   pin=descriptor['source_pin'])
            if not hmac.compare_digest(handle['seal'], expected):
                raise SidecarInventoryRefused(
                    f'{sidecar} sealed handle {handle["id"]!r} does not bind the declared '
                    'source pin')
            if descriptor.get('migration') is not None:
                replay_handle(handle_key, handle['seal'], handle_id=handle['id'],
                              pin=descriptor['target_pin'],
                              migration=descriptor['migration'])
        proven.append(f'{len(handles)} sealed handles bind the verified source pin')
        if descriptor.get('migration') is None:
            unproven.append('target handle resolution is refused until an explicit migration '
                            'decision is supplied')
        else:
            proven.append('each sealed handle is rebound only by an explicit migration decision')
        return mechanism, 'none', proven, unproven, None

    if mechanism == 'writable_recovery':
        if sidecar not in WRITABLE_CONTRACTS:
            raise SidecarInventoryRefused(f'{sidecar}: {_NO_SAFE_AUTHORITY_WRITABLE}')
        if descriptor['expected_lifetime'] == 'ephemeral':
            raise SidecarInventoryRefused(
                f'{sidecar} recovery target lifetime is ephemeral; recovery cannot be ephemeral')
        proven.append('sidecar-specific writable contract selected: '
                      + WRITABLE_CONTRACTS[sidecar])
        proven.append('target state is verified by that contract, not by copied row equality')
        return mechanism, 'writable', proven, unproven, None

    raise SidecarInventoryRefused(f'{sidecar} mechanism is not a recovery classification')


def _report_shell(scope, fence):
    return {
        'contract_version': CONTRACT_VERSION,
        'status': 'ready',
        'scope': scope,
        'writer_fence': fence.token,
        'descriptors': [],
        'refused': [],
        'cross_index_atomicity': False,
        'staged_operations': True,
        'source_read_only': True,
        'resumable': True,
        'automatic_retry': False,
    }


def plan(*, fence, scope, descriptors, backends, handle_key=None, recovery=None):
    """Read-only, fail-closed inventory and classification of every sidecar."""
    scope = _scope(scope)
    fence = _fence(fence)
    report = _report_shell(scope, fence)
    descriptors = _descriptors(descriptors)
    backends = _backends(backends)
    report['descriptor_digest'] = _digest([CONTRACT_VERSION, scope, fence.token, descriptors])
    ready = False
    claimed = set()
    for descriptor in descriptors:
        sidecar = descriptor['sidecar']
        try:
            if descriptor['scope'] != scope:
                raise SidecarInventoryRefused(
                    f'{sidecar} descriptor scope differs from the recovery plan scope')
            source = _readback(backends[sidecar]['source'], descriptor['source_index'], scope,
                               sidecar=sidecar, role='source')
            target = _readback(backends[sidecar]['target'], descriptor['target_index'], scope,
                               sidecar=sidecar, role='target')
            for role, observed in (('source', source), ('target', target)):
                pin = (observed['cluster_uuid'], observed['index_uuid'])
                if pin in claimed:
                    raise SidecarInventoryRefused(
                        f'{sidecar} {role} resolves to an index already claimed by another sidecar')
                claimed.add(pin)
            _verify_identity(descriptor, source, target, scope)
            classification, action, proven, unproven, snapshot = _classify(
                descriptor, source, target, backends=backends, fence=fence,
                handle_key=handle_key)
            quiescence, q_proven, q_unproven = _quiescence(descriptor, fence, action)
            if descriptor['mechanism'] == 'writable_recovery':
                _verify_adapter(descriptor, recovery)
            proven = proven + q_proven
            unproven = unproven + q_unproven
            counts = {'source': source['count'], 'target': target['count'], 'written': 0}
            report['descriptors'].append({
                'sidecar': sidecar,
                'status': 'verified',
                'classification': classification,
                'mechanism': descriptor['mechanism'],
                'action': action,
                'expected_lifetime': descriptor['expected_lifetime'],
                'quiescence': quiescence,
                'snapshot': snapshot,
                'source': _public(source),
                'target': _public(target),
                'counts': counts,
                'proven': proven,
                'unproven': unproven,
                'cross_index_atomicity': False,
            })
            ready = ready or action in ('copy', 'writable')
        except SidecarInventoryRefused as exc:
            report['status'] = 'refused'
            report['refused'].append({'sidecar': sidecar, 'status': 'refused',
                                      'reason': str(exc)})
            report['descriptors'].append({'sidecar': sidecar, 'status': 'refused',
                                          'reason': str(exc)})
            raise SidecarInventoryRefused(str(exc), report) from None
    report['status'] = 'ready' if ready else 'noop'
    report['counts'] = {
        'source': {item['sidecar']: item['source']['count'] for item in report['descriptors']},
        'target': {item['sidecar']: item['target']['count'] for item in report['descriptors']},
    }
    report['plan_digest'] = _digest({key: value for key, value in report.items()
                                     if key != 'plan_digest'})
    return report


def _verify_plan(planned, scope, descriptors, fence):
    if not isinstance(planned, dict) or planned.get('contract_version') != CONTRACT_VERSION:
        raise SidecarInventoryRefused('sidecar inventory plan contract mismatch')
    payload = {key: value for key, value in planned.items() if key != 'plan_digest'}
    if planned.get('plan_digest') != _digest(payload):
        raise SidecarInventoryRefused('sidecar inventory plan digest mismatch')
    if planned.get('scope') != scope:
        raise SidecarInventoryRefused('sidecar inventory plan scope changed')
    if planned.get('writer_fence') != fence.token:
        raise SidecarInventoryRefused('sidecar inventory plan is bound to another writer fence')
    if (planned.get('cross_index_atomicity') is not False
            or planned.get('staged_operations') is not True
            or planned.get('source_read_only') is not True
            or planned.get('resumable') is not True
            or planned.get('automatic_retry') is not False):
        raise SidecarInventoryRefused('sidecar inventory plan policy fields are invalid')
    expected_digest = _digest([CONTRACT_VERSION, scope, fence.token, descriptors])
    if planned.get('descriptor_digest') != expected_digest:
        raise SidecarInventoryRefused('sidecar inventory descriptors changed after planning')
    return planned


def _compare(planned, fresh):
    if planned.get('descriptor_digest') != fresh.get('descriptor_digest'):
        raise SidecarInventoryRefused('sidecar inventory descriptors changed after planning')
    planned_by = {item['sidecar']: item for item in planned['descriptors']}
    fresh_by = {item['sidecar']: item for item in fresh['descriptors']}
    for sidecar in SIDECARS:
        before, now = planned_by.get(sidecar), fresh_by.get(sidecar)
        if before is None or now is None or before.get('status') != 'verified':
            raise SidecarInventoryRefused(f'{sidecar} inventory entry changed after planning')
        if before['classification'] != now['classification']:
            raise SidecarInventoryRefused(f'{sidecar} classification changed after planning')
        if before['source']['pin'] != now['source']['pin']:
            raise SidecarInventoryRefused(f'{sidecar} source pin changed after planning')
        if before['source']['sha256'] != now['source']['sha256']:
            raise SidecarInventoryRefused(
                f'{sidecar} source rows changed after planning')
        if before['target']['pin'] != now['target']['pin']:
            raise SidecarInventoryRefused(f'{sidecar} target pin changed after planning')


def _copy_rows(descriptor, source_backend, target_backend, scope):
    rows = _documents(source_backend, descriptor['source_index'], scope)
    copied = 0
    for ident, source in rows:
        try:
            target_backend._request(
                'PUT', '/_create/' + ident + '?refresh=wait_for&wait_for_active_shards=all',
                source, allow_conflict=True)
        except Exception:
            existing = _documents(target_backend, descriptor['target_index'], scope)
            if dict(existing).get(ident) != source:
                raise
            continue
        copied += 1
    readback = _documents(target_backend, descriptor['target_index'], scope)
    expected = _digest(sorted([[ident, _digest(source)] for ident, source in rows]))
    actual = _digest(sorted([[ident, _digest(source)] for ident, source in readback]))
    if expected != actual or len(readback) != len(rows):
        raise RuntimeError('copied sidecar rows were not confirmed by exact readback')
    return copied


def _token_hashes(backend, index, scope):
    hashes = set()
    for _, source in _documents(backend, index, scope):
        credentials = source.get('credentials')
        if not isinstance(credentials, list):
            raise SidecarInventoryRefused('credential registry row is malformed')
        for credential in credentials:
            if isinstance(credential, dict) and isinstance(credential.get('token_hash'), str):
                hashes.add(credential['token_hash'])
    return hashes


def _recover_receipts(descriptor, adapter, planned):
    from palimpsest.opensearch_attribution import OpenSearchRetrievalAttribution
    from palimpsest.opensearch_attribution_recovery import apply as attribution_apply
    from palimpsest.opensearch_attribution_recovery import plan as attribution_plan

    recovery_view, live = adapter['recovery'], adapter['live']
    if (not isinstance(recovery_view, OpenSearchRetrievalAttribution)
            or getattr(recovery_view, '_recovery', None) is None):
        raise SidecarInventoryRefused('receipts recovery view is required')
    if (not isinstance(live, OpenSearchRetrievalAttribution)
            or getattr(live, '_recovery', None) is not None):
        raise SidecarInventoryRefused('receipts live target view is required')
    live_pin = getattr(getattr(live, '_index', None), '_pin', None)
    if live_pin is not None and list(live_pin) != descriptor['target_pin']:
        raise SidecarInventoryRefused('receipts live target index does not match the descriptor')
    if list(adapter['target_receipts']) != descriptor['target_pin']:
        raise SidecarInventoryRefused(
            'receipts migration target pin does not match the descriptor')
    migration_plan = attribution_plan(recovery_view, live, inventory=adapter['inventory'],
                                      target_receipts=adapter['target_receipts'])
    if migration_plan.get('status') not in ('ready', 'noop'):
        raise RuntimeError('receipt migration plan was not ready')
    result = attribution_apply(migration_plan, recovery_view, live,
                               target_receipts=adapter['target_receipts'])
    if result.get('status') not in ('applied', 'noop') or result.get('source_unchanged') is not True:
        raise RuntimeError('receipt migration was not confirmed with the source unchanged')
    return result['counts']['created']


def _recover_credentials(descriptor, adapter):
    from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry

    source, target = adapter['source'], adapter['target']
    if not isinstance(source, OpenSearchCredentialRegistry) or not isinstance(
            target, OpenSearchCredentialRegistry):
        raise SidecarInventoryRefused(
            'credentials writable recovery requires the credential registry rotation contract')
    source.verify()
    target.verify()
    if list(source._pin) != descriptor['source_pin'] or list(target._pin) != descriptor['target_pin']:
        raise SidecarInventoryRefused('credential registry pins do not match the descriptor')
    if target.recovery_principals():
        scope = descriptor['scope']
        source_hashes_now = _token_hashes(source.backend, descriptor['source_index'], scope)
        target_hashes_now = _token_hashes(target.backend, descriptor['target_index'], scope)
        if source_hashes_now & target_hashes_now:
            raise SidecarInventoryRefused(
                'a copied live credential token is present in the target authority')
        expected_rows = {(row['agent'], row['deployment'], row['role'])
                         for row in source.recovery_principals()}
        observed_rows = {(row['agent'], row['deployment'], row['role'])
                         for row in target.recovery_principals()}
        if observed_rows != expected_rows:
            raise SidecarInventoryRefused(
                'target credential registry is not a fresh authority; reissue requires a new '
                'registry or an exact replay of this recovery')
        return 0
    scope = descriptor['scope']
    source_hashes = _token_hashes(source.backend, descriptor['source_index'], scope)
    target_hashes = _token_hashes(target.backend, descriptor['target_index'], scope)
    if source_hashes & target_hashes:
        raise SidecarInventoryRefused(
            'a copied live credential token is present in the target authority')
    principals = source.recovery_principals()
    issued = []
    for principal in principals:
        result = target.provision(principal['agent'], principal['deployment'],
                                  principal['workspace'], principal['role'])
        issued.append(result['token'])
    expected = {(row['agent'], row['deployment']) for row in principals}
    readback = {(row['agent'], row['deployment']) for row in target.recovery_principals()}
    if readback != expected:
        raise RuntimeError('target credential readback is incomplete')
    target_hashes = _token_hashes(target.backend, descriptor['target_index'], scope)
    if target_hashes & source_hashes:
        raise RuntimeError('a reissued target credential copied a source token')
    for token in issued:
        target.authenticate(token)
        try:
            source.authenticate(token)
        except Exception:
            continue
        raise RuntimeError('a reissued target token also authenticates on the source')
    return len(principals)


def _recover_audit(descriptor, adapter, planned):
    from palimpsest.opensearch_audit import OpenSearchAuditChain

    source, target = adapter['source'], adapter['target']
    if not isinstance(source, OpenSearchAuditChain) or not isinstance(target, OpenSearchAuditChain):
        raise SidecarInventoryRefused(
            'audit writable recovery requires the append-preserving audit chain contract')
    report = source.verify()
    if not isinstance(report, dict) or report.get('valid') is not True:
        raise SidecarInventoryRefused('source audit chain is invalid')
    if (list(source.repository._pin) != descriptor['source_pin']
            or list(target.repository._pin) != descriptor['target_pin']):
        raise SidecarInventoryRefused('audit chain pins do not match the descriptor')
    source_events = source.read()
    request_id = 'sidecar-recovery-genesis:' + planned['plan_digest']
    existing = target.read()
    if existing:
        if len(existing) != 1 or existing[0].get('request_id') != request_id:
            raise SidecarInventoryRefused(
                'target audit chain already contains events unrelated to this recovery')
        return 0
    event = {
        'request_id': request_id,
        'principal': 'recovery-operator',
        'operation': 'recovery_genesis',
        'resource': 'opensearch-sidecar-inventory',
        'outcome': 'ok',
        'details': {
            'source_sha256': descriptor['expected_source_rows']['sha256'],
            'source_event_count': len(source_events),
            'recovery_plan_id': planned['plan_digest'],
        },
    }
    appended = target.append(event)
    target_events = target.read()
    match = [item for item in target_events if item.get('request_id') == request_id]
    if (len(match) != 1 or not isinstance(appended, dict)
            or appended.get('entry_hash') != match[0].get('entry_hash')):
        raise RuntimeError('target audit genesis was not confirmed by exact readback')
    if source.read() != source_events:
        raise RuntimeError('source audit chain changed during recovery')
    return 1


def _recover_bsc(descriptor, adapter, planned, authority_descriptor):
    from palimpsest.opensearch_hms import OpenSearchBSC

    target, authority = adapter['target'], adapter['authority']
    if not isinstance(target, OpenSearchBSC):
        raise SidecarInventoryRefused(
            'bsc writable recovery requires the verified OpenSearchBSC rebuild path')
    if target.backend.index != descriptor['target_index']:
        raise SidecarInventoryRefused('bsc target does not target the declared concrete index')
    pin = list(target.authority._pin)
    if pin not in (authority_descriptor['source_pin'], authority_descriptor['target_pin']):
        raise SidecarInventoryRefused(
            'bsc rebuild authority pin is not a verified authority sidecar pin')
    rows = _documents(target.authority.backend, target.authority.backend.index,
                      descriptor['scope'])
    written = 0
    for ident, _ in rows:
        target.write(ident)
        written += 1
    readback = _documents(target.backend, descriptor['target_index'], descriptor['scope'])
    if len(readback) != len(rows):
        raise RuntimeError('bsc rebuild readback count differs from the source authority')
    expected = {}
    for ident, _ in rows:
        current = target.authority.inspect(ident)
        expected[ident] = (current['revision'],
                           hashlib.sha256(current['content'].encode()).hexdigest())
    for _, source in readback:
        parent = expected.get(source.get('source_id'))
        if parent is None or (source.get('source_revision'),
                              source.get('source_sha256')) != parent:
            raise RuntimeError('bsc rebuild row binding differs from the source authority')
    return written


def _recover_documents(descriptor, adapter):
    from palimpsest.opensearch_document_sync import OpenSearchDocumentSync

    target = adapter['target']
    if not isinstance(target, OpenSearchDocumentSync):
        raise SidecarInventoryRefused(
            'documents writable recovery requires the verified OpenSearchDocumentSync path')
    if target.backend.index != descriptor['target_index']:
        raise SidecarInventoryRefused('documents target does not target the declared concrete index')
    producer = adapter['items']
    if not callable(producer):
        raise SidecarInventoryRefused('documents recovery requires a verified item provider')
    items = producer()
    if not isinstance(items, list):
        raise SidecarInventoryRefused('documents item provider did not return a list')
    result = target.sync(items, principal=adapter['principal'])
    readback = _documents(target.backend, descriptor['target_index'], descriptor['scope'])
    expected = {(item.get('external_id'), item.get('revision')) for item in items
                if isinstance(item, dict)}
    actual = {(source.get('external_id'), source.get('source_revision'))
              for _, source in readback}
    if expected != actual:
        raise RuntimeError('document resync readback does not match the verified source items')
    return result.get('created', 0) + result.get('updated', 0)


def _recover_writable(sidecar, descriptor, adapter, planned, descriptors_by_sidecar):
    if sidecar == 'receipts':
        return _recover_receipts(descriptor, adapter, planned)
    if sidecar == 'credentials':
        return _recover_credentials(descriptor, adapter)
    if sidecar == 'audit':
        return _recover_audit(descriptor, adapter, planned)
    if sidecar == 'bsc':
        return _recover_bsc(descriptor, adapter, planned,
                            descriptors_by_sidecar['authority'])
    if sidecar == 'documents':
        return _recover_documents(descriptor, adapter)
    raise SidecarInventoryRefused(f'{sidecar} has no safe writable recovery contract')


def _completed(prior_receipt, planned):
    if prior_receipt is None:
        return {}
    if (not isinstance(prior_receipt, dict)
            or prior_receipt.get('contract_version') != CONTRACT_VERSION
            or prior_receipt.get('plan_digest') != planned['plan_digest']):
        raise SidecarInventoryRefused('prior receipt belongs to another recovery plan')
    sidecars = prior_receipt.get('sidecars')
    if not isinstance(sidecars, list):
        raise SidecarInventoryRefused('prior receipt is invalid')
    return {item['sidecar']: item for item in sidecars
            if isinstance(item, dict) and item.get('status') in ('applied', 'noop')}


def _receipt(planned):
    return {
        'contract_version': CONTRACT_VERSION,
        'status': 'partial',
        'scope': planned['scope'],
        'plan_digest': planned['plan_digest'],
        'descriptor_digest': planned['descriptor_digest'],
        'sidecars': [],
        'pending': [],
        'cross_index_atomicity': False,
        'staged_operations': True,
        'source_read_only': True,
        'resumable': True,
        'automatic_retry': False,
    }


def _verify_planned_readback(planned, prepared, backends, scope):
    planned_by = {item['sidecar']: item for item in planned['descriptors']}
    for descriptor in prepared:
        sidecar = descriptor['sidecar']
        before = planned_by.get(sidecar)
        if before is None or before.get('status') != 'verified':
            raise SidecarInventoryRefused(f'{sidecar} has no verified inventory entry')
        source = _readback(backends[sidecar]['source'], descriptor['source_index'], scope,
                           sidecar=sidecar, role='source')
        target = _readback(backends[sidecar]['target'], descriptor['target_index'], scope,
                           sidecar=sidecar, role='target')
        if source['pin'] != descriptor['source_pin']:
            raise SidecarInventoryRefused(f'{sidecar} source pin changed after planning')
        if source['sha256'] != before['source']['sha256'] or source['count'] != before['source']['count']:
            raise SidecarInventoryRefused(f'{sidecar} source rows changed after planning')
        if target['pin'] != descriptor['target_pin']:
            raise SidecarInventoryRefused(f'{sidecar} target pin changed after planning')


def apply(planned, *, fence, scope, descriptors, backends, recovery=None, handle_key=None,
          prior_receipt=None):
    """Execute the writable sidecar contracts, one verified sidecar at a time."""
    scope = _scope(scope)
    fence = _fence(fence)
    prepared = _descriptors(descriptors)
    backends = _backends(backends)
    _verify_plan(planned, scope, prepared, fence)
    _verify_planned_readback(planned, prepared, backends, scope)
    fresh = plan(fence=fence, scope=scope, descriptors=descriptors, backends=backends,
                 handle_key=handle_key, recovery=recovery)
    _compare(planned, fresh)
    done = _completed(prior_receipt, planned)
    planned_by = {item['sidecar']: item for item in planned['descriptors']}
    fresh_by = {item['sidecar']: item for item in fresh['descriptors']}
    descriptors_by_sidecar = {item['sidecar']: item for item in prepared}
    receipt = _receipt(planned)
    for descriptor in prepared:
        forecast = planned_by[descriptor['sidecar']]
        receipt['sidecars'].append({
            'sidecar': descriptor['sidecar'],
            'classification': forecast['classification'],
            'status': 'pending',
            'counts': {'source': forecast['source']['count'],
                       'target': forecast['target']['count'], 'written': 0},
            'source_sha256_before': forecast['source']['sha256'],
            'source_sha256_after': forecast['source']['sha256'],
            'source_unchanged': True,
            'target_pin': forecast['target']['pin'],
        })
    by_sidecar = {item['sidecar']: item for item in receipt['sidecars']}

    def pending():
        return [item['sidecar'] for item in prepared if by_sidecar[item['sidecar']]['status']
                in ('pending', 'failed')]

    for descriptor in prepared:
        sidecar = descriptor['sidecar']
        entry = by_sidecar[sidecar]
        if sidecar in done:
            previous = done[sidecar]
            entry.update({key: previous.get(key, entry[key])
                          for key in ('status', 'counts', 'source_sha256_before',
                                      'source_sha256_after', 'source_unchanged')})
            continue
        try:
            fence.assert_held()
            action = fresh_by[sidecar]['action']
            written = 0
            if action == 'copy':
                written = _copy_rows(descriptor, backends[sidecar]['source'],
                                     backends[sidecar]['target'], scope)
            elif action == 'writable':
                written = _recover_writable(sidecar, descriptor,
                                            (recovery or {}).get(sidecar), planned,
                                            descriptors_by_sidecar)
            source_after = _readback(backends[sidecar]['source'], descriptor['source_index'],
                                     scope, sidecar=sidecar, role='source')
            target_after = _readback(backends[sidecar]['target'], descriptor['target_index'],
                                     scope, sidecar=sidecar, role='target')
            if source_after['sha256'] != entry['source_sha256_before']:
                entry.update({'source_sha256_after': source_after['sha256'],
                              'source_unchanged': False, 'status': 'failed',
                              'error': 'source rows changed during recovery'})
                receipt['pending'] = pending()
                raise SidecarInventoryIncomplete(receipt)
            entry.update({
                'status': 'applied' if written else 'noop',
                'counts': {'source': source_after['count'],
                           'target': target_after['count'], 'written': written},
                'source_sha256_after': source_after['sha256'],
                'source_unchanged': True,
            })
        except SidecarInventoryIncomplete:
            raise
        except Exception as exc:
            entry['status'] = 'failed'
            entry['error'] = str(exc)
            try:
                source_after = _readback(backends[sidecar]['source'],
                                         descriptor['source_index'], scope,
                                         sidecar=sidecar, role='source')
                entry['source_sha256_after'] = source_after['sha256']
                entry['source_unchanged'] = (
                    source_after['sha256'] == entry['source_sha256_before'])
            except Exception:
                entry['source_unchanged'] = False
            receipt['pending'] = pending()
            receipt['status'] = 'partial'
            if isinstance(exc, SidecarInventoryRefused):
                exc.report = receipt
                raise
            raise SidecarInventoryIncomplete(receipt) from None
    if any(item['source_unchanged'] is not True for item in receipt['sidecars']):
        receipt['pending'] = []
        raise SidecarInventoryIncomplete(receipt)
    receipt['status'] = ('noop' if all(item['counts']['written'] == 0
                                       for item in receipt['sidecars']) else 'applied')
    receipt['counts'] = {
        sidecar: dict(by_sidecar[sidecar]['counts']) for sidecar in SIDECARS}
    return receipt


def _migration(value):
    if not isinstance(value, dict):
        raise SidecarInventoryRefused('explicit handle migration decision is invalid')
    atomic = set(value) & _ATOMICITY
    if atomic:
        raise SidecarInventoryRefused(
            'a migration that claims cross-index atomicity is refused: '
            + ','.join(sorted(atomic)))
    if set(value) != {'contract_version', 'handle_id', 'source_pin', 'target_pin', 'decision'}:
        raise SidecarInventoryRefused('explicit handle migration decision is invalid')
    if value.get('contract_version') != MIGRATION_CONTRACT:
        raise SidecarInventoryRefused('handle migration contract version mismatch')
    if value.get('decision') not in ('explicit-reissue', 'explicit-rebind'):
        raise SidecarInventoryRefused('handle migration decision is unsupported')
    prepared = {
        'contract_version': MIGRATION_CONTRACT,
        'handle_id': _text(value['handle_id'], 'handle migration id', 128),
        'source_pin': _pin(value['source_pin'], 'handle migration source pin'),
        'target_pin': _pin(value['target_pin'], 'handle migration target pin'),
        'decision': value['decision'],
    }
    if prepared['source_pin'] == prepared['target_pin']:
        raise SidecarInventoryRefused('handle migration must bind distinct authorities')
    return prepared


def seal_handle(key, *, handle_id, pin):
    """Seal one public handle to the exact cluster/index pin that issued it."""
    key = _key(key)
    handle_id = _text(handle_id, 'handle id', 128)
    pin = _pin(pin, 'handle pin')
    return hmac.new(key, _canonical([HANDLE_CONTRACT, 'handle', handle_id, pin]).encode('ascii'),
                    hashlib.sha256).hexdigest()


def replay_handle(key, sealed, *, handle_id, pin, migration=None):
    """Replay a sealed handle on its own authority, or after an explicit migration."""
    key = _key(key)
    handle_id = _text(handle_id, 'handle id', 128)
    pin = _pin(pin, 'handle pin')
    sealed = _hex64(sealed, 'sealed handle')
    if hmac.compare_digest(sealed, seal_handle(key, handle_id=handle_id, pin=pin)):
        return {'contract_version': HANDLE_CONTRACT, 'status': 'replayed',
                'handle_id': handle_id, 'pin': pin, 'bound_to_migration': False,
                'cross_index_atomicity': False}
    if migration is None:
        raise SidecarInventoryRefused(
            'sealed handle does not bind this authority; an explicit migration decision is '
            'required before replay')
    decision = _migration(migration)
    if decision['handle_id'] != handle_id:
        raise SidecarInventoryRefused('explicit migration decision is for another handle')
    if decision['target_pin'] != pin:
        raise SidecarInventoryRefused('explicit migration decision targets another authority')
    if not hmac.compare_digest(sealed, seal_handle(key, handle_id=handle_id,
                                                  pin=decision['source_pin'])):
        raise SidecarInventoryRefused(
            'sealed handle does not bind the migration source authority')
    return {'contract_version': HANDLE_CONTRACT, 'status': 'replayed',
            'handle_id': handle_id, 'pin': pin, 'bound_to_migration': True,
            'migration_digest': _digest(decision), 'cross_index_atomicity': False}
