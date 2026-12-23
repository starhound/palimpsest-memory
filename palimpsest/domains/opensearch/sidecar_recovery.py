"""Explicit staged cutover across native authority sidecars.

Recovery is deliberately not a blind cross-index restore. The operator supplies
an exact, bounded manifest and source/target identities for every sidecar, holds
a writer fence, and provides sidecar-specific adapters. Restored credentials and
source-bound audit archives are read-only: target credentials are reissued only
after principal/scope validation and the target audit chain gets a recovery
genesis event linked to the verified source manifest. BSC is rebuilt from
authoritative recovered rows, documents are resynced from a verified connector,
and receipts reuse the explicit attribution migration contract.

OpenSearch has no cross-index transaction. A failed run returns a resumable
partial receipt; re-running ``apply`` with that receipt skips confirmed stages.
Every write is followed by exact readback, and no stage runs after the fence is
lost.
"""
from __future__ import annotations

import hashlib
import json
import re

from palimpsest.security import ROLES

CONTRACT_VERSION = 'opensearch-sidecar-recovery-v1'
MAX_ITEMS = 1000
MAX_MANIFEST_BYTES = 1024 * 1024
SIDECARS = ('authority', 'receipts', 'credentials', 'audit', 'bsc', 'documents')
STAGES = ('credentials', 'audit_genesis', 'bsc', 'documents', 'receipts')
_OPAQUE = re.compile(r'[A-Za-z0-9_.:-]{1,256}\Z')
_HEX = frozenset('0123456789abcdef')


class SidecarRecoveryRefused(ValueError):
    """A prerequisite, identity, manifest or adapter is missing or contradictory."""


class SidecarRecoveryIncomplete(RuntimeError):
    """Some stages were confirmed; retry the same plan with the returned receipt."""

    def __init__(self, receipt):
        self.receipt = receipt
        super().__init__('sidecar recovery incomplete; retry the same plan with the receipt')


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'),
                      allow_nan=False)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode('utf-8')).hexdigest()


def _text(value, name, limit=256):
    if (not isinstance(value, str) or not value or len(value) > limit or '\x00' in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise SidecarRecoveryRefused(f'invalid {name}')
    return value


def _identity(value, name):
    if (type(value) is not tuple or len(value) != 2
            or any(not isinstance(item, str) or _OPAQUE.fullmatch(item) is None
                   or item == '_na_' for item in value)):
        raise SidecarRecoveryRefused(f'sidecar identity is invalid: {name}')
    return value


def _identities(value, name):
    if not isinstance(value, dict) or set(value) != set(SIDECARS):
        raise SidecarRecoveryRefused(f'sidecar identity set is incomplete: {name}')
    return {key: _identity(value[key], key) for key in SIDECARS}


def _adapters(value):
    if not isinstance(value, dict):
        raise SidecarRecoveryRefused('sidecar adapters are incomplete')
    expected = {
        'credentials': ('source', 'target'),
        'audit': ('source', 'target'),
        'bsc': ('rows', 'rebuild', 'readback'),
        'documents': ('resync', 'readback'),
        'receipts': ('plan', 'apply', 'readback'),
    }
    if set(value) != set(expected):
        missing = sorted(set(expected) - set(value))
        extra = sorted(set(value) - set(expected))
        raise SidecarRecoveryRefused(
            'sidecar adapters are incomplete: ' + ','.join(missing or extra))
    for sidecar, keys in expected.items():
        adapter = value[sidecar]
        if not isinstance(adapter, dict) or set(adapter) != set(keys):
            raise SidecarRecoveryRefused(f'{sidecar} recovery adapter is invalid')
        for key in keys:
            if key not in ('source', 'target') and not callable(adapter[key]):
                raise SidecarRecoveryRefused(f'{sidecar} recovery adapter is invalid')
        for key in ('source', 'target') if sidecar in ('credentials', 'audit') else ():
            if adapter[key] is None:
                raise SidecarRecoveryRefused(f'{sidecar} recovery adapter is invalid')
    return value


def _fence(value):
    if (value is None or not callable(getattr(value, 'assert_held', None))
            or not isinstance(getattr(value, 'token', None), str)
            or not value.token or len(value.token) > 256):
        raise SidecarRecoveryRefused('an explicit writer fence is required')
    return value


def _manifest(value, source, target, scope):
    if not isinstance(value, dict) or set(value) != {
            'contract_version', 'scope', 'source_identity', 'target_identity',
            'items', 'manifest_digest'}:
        raise SidecarRecoveryRefused('recovery manifest has an unsupported shape')
    if value.get('contract_version') != CONTRACT_VERSION:
        raise SidecarRecoveryRefused('recovery manifest contract version mismatch')
    if value.get('scope') != scope:
        raise SidecarRecoveryRefused('recovery manifest scope mismatch')
    if value.get('source_identity') != {key: list(item) for key, item in source.items()}:
        raise SidecarRecoveryRefused('recovery manifest source identity mismatch')
    if value.get('target_identity') != {key: list(item) for key, item in target.items()}:
        raise SidecarRecoveryRefused('recovery manifest target identity mismatch')
    payload = {key: item for key, item in value.items() if key != 'manifest_digest'}
    if value.get('manifest_digest') != _digest(payload):
        raise SidecarRecoveryRefused('recovery manifest digest mismatch')
    items = value.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise SidecarRecoveryRefused('recovery manifest is empty or out of bounds')
    seen, prepared = set(), []
    for item in items:
        if not isinstance(item, dict) or set(item) != {'sidecar', 'id', 'sha256', 'count'}:
            raise SidecarRecoveryRefused('recovery manifest item is invalid')
        sidecar, ident = item.get('sidecar'), item.get('id')
        if sidecar not in SIDECARS or not isinstance(ident, str) or not ident or len(ident) > 256:
            raise SidecarRecoveryRefused('recovery manifest item is invalid')
        if (not isinstance(item.get('sha256'), str) or len(item['sha256']) != 64
                or any(char not in _HEX for char in item['sha256'])
                or type(item.get('count')) is not int or not 1 <= item['count'] <= MAX_ITEMS):
            raise SidecarRecoveryRefused('recovery manifest item is invalid')
        key = (sidecar, ident)
        if key in seen:
            raise SidecarRecoveryRefused('recovery manifest repeats an item')
        seen.add(key)
        prepared.append({'sidecar': sidecar, 'id': ident, 'sha256': item['sha256'],
                         'count': item['count']})
    if len(_canonical(value).encode('utf-8')) > MAX_MANIFEST_BYTES:
        raise SidecarRecoveryRefused('recovery manifest exceeds its bound')
    return prepared


def _plan_payload(planned):
    return {key: value for key, value in planned.items() if key != 'plan_digest'}


def _observed_identity(value):
    for attribute in ('_pin', 'pin', 'identity'):
        candidate = getattr(value, attribute, None)
        if (isinstance(candidate, tuple) and len(candidate) == 2
                and all(isinstance(item, str) for item in candidate)):
            return candidate
    repository = getattr(value, 'repository', None)
    if repository is not None and repository is not value:
        return _observed_identity(repository)
    return None


def _verify_adapter_identities(adapters, source, target):
    for sidecar in ('credentials', 'audit'):
        for role, expected in (('source', source), ('target', target)):
            observed = _observed_identity(adapters[sidecar][role])
            if observed is not None and observed != expected[sidecar]:
                raise SidecarRecoveryRefused(
                    f'{sidecar} adapter {role} identity does not match the declared sidecar')


def plan(*, fence, source, target, manifest, adapters):
    """Read-only recovery plan; every refusal happens before a target write."""
    fence = _fence(fence)
    source = _identities(source, 'source')
    target = _identities(target, 'target')
    for sidecar in SIDECARS:
        if source[sidecar] == target[sidecar]:
            raise SidecarRecoveryRefused('source and target sidecar identities must be distinct')
    if not isinstance(manifest, dict) or not isinstance(manifest.get('scope'), dict):
        raise SidecarRecoveryRefused('recovery manifest scope is required')
    scope = {'namespace': _text(manifest['scope'].get('namespace'), 'namespace'),
             'workspace': _text(manifest['scope'].get('workspace'), 'workspace')}
    if set(manifest['scope']) != {'namespace', 'workspace'}:
        raise SidecarRecoveryRefused('recovery manifest scope is invalid')
    adapters = _adapters(adapters)
    items = _manifest(manifest, source, target, scope)
    # Read-only identity verification where the adapter provides it.
    _verify_adapter_identities(adapters, source, target)
    for sidecar in ('credentials', 'audit'):
        for role in ('source', 'target'):
            verify = getattr(adapters[sidecar][role], 'verify', None)
            if callable(verify):
                verify()
    result = {
        'contract_version': CONTRACT_VERSION,
        'status': 'ready',
        'scope': scope,
        'source_identity': {key: list(value) for key, value in source.items()},
        'target_identity': {key: list(value) for key, value in target.items()},
        'manifest_digest': manifest['manifest_digest'],
        'manifest_items': items,
        'manifest_counts': {sidecar: sum(item['count'] for item in items
                                         if item['sidecar'] == sidecar) for sidecar in SIDECARS},
        'stages': list(STAGES),
        'writer_fence': fence.token,
        'cross_index_atomicity': False,
        'staged_cutover': True,
        'source_read_only': True,
        'resumable': True,
        'automatic_retry': False,
    }
    result['plan_digest'] = _digest(result)
    return result


def _verify_plan(planned, source, target, fence, adapters):
    if not isinstance(planned, dict) or planned.get('contract_version') != CONTRACT_VERSION:
        raise SidecarRecoveryRefused('sidecar recovery plan contract mismatch')
    if planned.get('plan_digest') != _digest(_plan_payload(planned)):
        raise SidecarRecoveryRefused('sidecar recovery plan digest mismatch')
    if planned.get('writer_fence') != fence.token:
        raise SidecarRecoveryRefused('sidecar recovery plan is bound to another writer fence')
    if planned.get('stages') != list(STAGES):
        raise SidecarRecoveryRefused('sidecar recovery plan stage list is invalid')
    if planned.get('source_identity') != {key: list(value) for key, value in source.items()}:
        raise SidecarRecoveryRefused('sidecar recovery plan source identity changed')
    if planned.get('target_identity') != {key: list(value) for key, value in target.items()}:
        raise SidecarRecoveryRefused('sidecar recovery plan target identity changed')
    if (planned.get('cross_index_atomicity') is not False
            or planned.get('staged_cutover') is not True
            or planned.get('source_read_only') is not True
            or planned.get('resumable') is not True
            or planned.get('automatic_retry') is not False):
        raise SidecarRecoveryRefused('sidecar recovery plan policy fields are invalid')
    manifest = {
        'contract_version': CONTRACT_VERSION,
        'scope': planned['scope'],
        'source_identity': planned['source_identity'],
        'target_identity': planned['target_identity'],
        'items': planned.get('manifest_items'),
        'manifest_digest': planned.get('manifest_digest'),
    }
    _manifest(manifest, source, target, planned['scope'])
    _adapters(adapters)
    _verify_adapter_identities(adapters, source, target)
    return planned


def _principals(registry, *, role):
    load = getattr(registry, 'recovery_principals', None)
    if not callable(load):
        raise SidecarRecoveryRefused('credential registry recovery inventory is unavailable')
    rows = load()
    if not isinstance(rows, list) or len(rows) > MAX_ITEMS:
        raise SidecarRecoveryRefused('credential recovery inventory is invalid')
    prepared, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise SidecarRecoveryRefused('credential recovery inventory is invalid')
        agent = _text(row.get('agent'), 'credential agent')
        deployment = _text(row.get('deployment'), 'credential deployment')
        workspace = _text(row.get('workspace'), 'credential workspace')
        principal_id = _text(row.get('principal_id'), 'credential principal id')
        if (row.get('role') not in ROLES
                or not isinstance(row.get('credentials'), list)
                or any(not isinstance(cred, dict) or not isinstance(cred.get('id'), str)
                       or not cred['id'] or not (
                           cred.get('revoked_at') is None
                           or isinstance(cred.get('revoked_at'), str))
                       for cred in row['credentials'])):
            raise SidecarRecoveryRefused('credential recovery inventory is invalid')
        if (agent, deployment) in seen:
            raise SidecarRecoveryRefused('credential recovery inventory repeats a principal')
        seen.add((agent, deployment))
        prepared.append({'principal_id': principal_id, 'agent': agent,
                         'deployment': deployment, 'workspace': workspace,
                         'role': row['role'], 'credentials': row['credentials']})
    return prepared


def _preflight_credentials(adapters, scope):
    source = _principals(adapters['credentials']['source'], role='source')
    target = _principals(adapters['credentials']['target'], role='target')
    source_identities = {(row['agent'], row['deployment']): row for row in source}
    for row in source:
        if row['workspace'] != scope['workspace']:
            raise SidecarRecoveryRefused('source credential scope mismatch')
    for row in target:
        parent = source_identities.get((row['agent'], row['deployment']))
        if (row['workspace'] != scope['workspace'] or parent is None
                or parent['role'] != row['role']):
            raise SidecarRecoveryRefused('target credential registry conflicts with recovery')
    return source


def _preflight_audit(adapters, planned):
    report = adapters['audit']['source'].verify()
    if not isinstance(report, dict) or report.get('valid') is not True:
        raise SidecarRecoveryRefused('source audit chain is invalid')
    events = adapters['audit']['source'].read()
    if not isinstance(events, list):
        raise SidecarRecoveryRefused('source audit chain is unreadable')
    expected = planned['manifest_counts']['audit']
    if len(events) != expected:
        raise SidecarRecoveryRefused('source audit count differs from the recovery manifest')
    target_events = adapters['audit']['target'].read()
    request_id = 'recovery-genesis:' + planned['manifest_digest']
    for event in target_events:
        if event.get('request_id') != request_id:
            raise SidecarRecoveryRefused('target audit chain already contains unrelated events')
    return report, events


def _preflight_rows(adapters, planned):
    load = adapters['bsc']['rows']
    rows = load()
    if not isinstance(rows, list) or len(rows) > MAX_ITEMS:
        raise SidecarRecoveryRefused('authority recovery rows are invalid')
    expected = {(item['id'], item['sha256']) for item in planned['manifest_items']
                if item['sidecar'] == 'authority'}
    actual = set()
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('id'), str)
                or not isinstance(row.get('sha256'), str)
                or (row['id'], row['sha256']) not in expected):
            raise SidecarRecoveryRefused('authority row is not in the verified recovery manifest')
        actual.add((row['id'], row['sha256']))
    if actual != expected:
        raise SidecarRecoveryRefused('authority recovered rows differ from the manifest')
    if planned['manifest_counts']['authority'] != len(rows):
        raise SidecarRecoveryRefused('authority row count differs from the recovery manifest')
    return rows


def _stage(receipt, stage, status, **details):
    receipt['stages'].append({'stage': stage, 'status': status, **details})


def _completed(prior_receipt, planned):
    if prior_receipt is None:
        return {}
    if not isinstance(prior_receipt, dict) or prior_receipt.get('plan_digest') != planned['plan_digest']:
        raise SidecarRecoveryRefused('prior sidecar recovery receipt belongs to another plan')
    stages = prior_receipt.get('stages')
    if not isinstance(stages, list):
        raise SidecarRecoveryRefused('prior sidecar recovery receipt is invalid')
    return {item['stage']: item for item in stages
            if isinstance(item, dict) and item.get('status') in ('applied', 'noop')}


def apply(planned, *, fence, source, target, adapters, prior_receipt=None):
    """Execute the staged cutover; returns applied/noop or a resumable partial."""
    fence = _fence(fence)
    source = _identities(source, 'source')
    target = _identities(target, 'target')
    adapters = _adapters(adapters)
    _verify_plan(planned, source, target, fence, adapters)
    done = _completed(prior_receipt, planned)
    scope = planned['scope']
    source_principals = _preflight_credentials(adapters, scope)
    audit_report, source_events = _preflight_audit(adapters, planned)
    rows = _preflight_rows(adapters, planned)
    receipt = {
        'contract_version': CONTRACT_VERSION,
        'status': 'partial',
        'scope': scope,
        'plan_digest': planned['plan_digest'],
        'manifest_digest': planned['manifest_digest'],
        'stages': [],
        'cross_index_atomicity': False,
        'staged_cutover': True,
        'source_read_only': True,
        'resumable': True,
        'automatic_retry': False,
    }
    # Completed stages are reported unchanged so the same receipt remains a
    # valid resume token.
    for stage in STAGES:
        if stage in done:
            receipt['stages'].append(dict(done[stage]))
    try:
        if 'credentials' not in done:
            fence.assert_held()
            existing = {(row['agent'], row['deployment'])
                        for row in _principals(adapters['credentials']['target'], role='target')}
            issued = []
            for principal in source_principals:
                if (principal['agent'], principal['deployment']) in existing:
                    continue
                result = adapters['credentials']['target'].provision(
                    principal['agent'], principal['deployment'], principal['workspace'],
                    principal['role'])
                if (not isinstance(result, dict) or not isinstance(result.get('token'), str)
                        or not result['token']):
                    raise RuntimeError('target credential reissue was not confirmed')
                issued.append({'agent': principal['agent'], 'deployment': principal['deployment'],
                               'role': principal['role'], 'token': result['token']})
            readback = {(row['agent'], row['deployment'])
                        for row in _principals(adapters['credentials']['target'], role='target')}
            expected = {(row['agent'], row['deployment']) for row in source_principals}
            if readback != expected:
                raise RuntimeError('target credential readback is incomplete')
            _stage(receipt, 'credentials', 'applied', principals=len(readback),
                   tokens_issued=issued, source_credentials_unchanged=True)

        if 'audit_genesis' not in done:
            fence.assert_held()
            request_id = 'recovery-genesis:' + planned['manifest_digest']
            event = {
                'request_id': request_id,
                'principal': 'recovery-operator',
                'operation': 'recovery_genesis',
                'resource': 'opensearch-sidecar-recovery',
                'outcome': 'ok',
                'details': {
                    'source_manifest_sha256': planned['manifest_digest'],
                    'source_event_count': len(source_events),
                    'source_head_id': str(audit_report.get('head_event_id') or 'empty'),
                },
            }
            appended = adapters['audit']['target'].append(event)
            target_events = adapters['audit']['target'].read()
            match = [item for item in target_events if item.get('request_id') == request_id]
            if (len(match) != 1
                    or match[0].get('details') != event['details']
                    or not isinstance(appended, dict)
                    or appended.get('entry_hash') != match[0].get('entry_hash')):
                raise RuntimeError('target audit genesis was not confirmed by readback')
            _stage(receipt, 'audit_genesis', 'applied', request_id=request_id,
                   source_event_count=len(source_events),
                   source_head_id=event['details']['source_head_id'],
                   entry_hash=appended['entry_hash'])

        if 'bsc' not in done:
            fence.assert_held()
            rebuilt = adapters['bsc']['rebuild'](rows)
            readback = adapters['bsc']['readback']()
            if not isinstance(rebuilt, dict) or rebuilt != readback:
                raise RuntimeError('BSC rebuild was not confirmed by exact readback')
            _stage(receipt, 'bsc', 'applied', count=rebuilt.get('count'),
                   digest=rebuilt.get('digest'))

        if 'documents' not in done:
            fence.assert_held()
            resynced = adapters['documents']['resync']()
            readback = adapters['documents']['readback']()
            if not isinstance(resynced, dict) or resynced != readback:
                raise RuntimeError('document resync was not confirmed by exact readback')
            _stage(receipt, 'documents', 'applied', count=resynced.get('count'),
                   digest=resynced.get('digest'))

        if 'receipts' not in done:
            fence.assert_held()
            migration = adapters['receipts']['plan']()
            applied = adapters['receipts']['apply'](migration)
            readback = adapters['receipts']['readback']()
            if (not isinstance(applied, dict) or applied.get('status') not in ('applied', 'noop')
                    or applied != readback):
                raise RuntimeError('receipt migration was not confirmed by exact readback')
            _stage(receipt, 'receipts', applied['status'],
                   created=applied.get('created'), unchanged=applied.get('unchanged'))
    except Exception as exc:
        if isinstance(exc, SidecarRecoveryRefused):
            raise
        receipt['error'] = str(exc)
        receipt['pending'] = [stage for stage in STAGES
                              if stage not in {item['stage'] for item in receipt['stages']}]
        raise SidecarRecoveryIncomplete(receipt) from None

    completed = {item['stage'] for item in receipt['stages']}
    if not set(STAGES).issubset(completed):
        receipt['pending'] = [stage for stage in STAGES if stage not in completed]
        raise SidecarRecoveryIncomplete(receipt)
    receipt['status'] = 'noop' if set(done) == set(STAGES) else 'applied'
    return receipt


def resume(planned, *, fence, source, target, adapters, receipt):
    """Continue a partial receipt without repeating confirmed writes."""
    return apply(planned, fence=fence, source=source, target=target,
                 adapters=adapters, prior_receipt=receipt)
