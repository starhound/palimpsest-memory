"""Staged cross-sidecar recovery: explicit, fenced, resumable, never atomic."""
import hashlib
import json
import unittest

from palimpsest.opensearch_sidecar_recovery import (
    CONTRACT_VERSION,
    SidecarRecoveryIncomplete,
    SidecarRecoveryRefused,
    apply,
    plan,
)
from tests.test_opensearch_authority import OpenSearchFixture


class CredentialFixture(OpenSearchFixture):
    """Search-enough fixture for the real credential registry inventory."""

    index = 'credential-recovery-fixture'

    def _request(self, method, path, body=None, **kwargs):
        if path.startswith('/_search') and method == 'POST':
            hits = list(self.documents.values())
            for clause in body['query']['bool']['filter']:
                field, value = next(iter(clause['term'].items()))
                hits = [hit for hit in hits if hit['_source'].get(field) == value]
            if 'sort' in body:
                hits.sort(key=lambda hit: hit['_id'])
            hits = hits[:body['size']]
            return {'timed_out': False,
                    '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                    'hits': {'total': {'relation': 'eq', 'value': len(hits)},
                             'hits': hits}}
        return super()._request(method, path, body, **kwargs)


class CredentialRecoveryInventoryTests(unittest.TestCase):
    def test_real_registry_inventory_is_read_only_and_content_free(self):
        from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry

        backend = CredentialFixture()
        registry = OpenSearchCredentialRegistry(backend, 'team', 'recovery')
        registry.initialize()
        issued = registry.provision('hermes', 'main', 'recovery', 'agent')
        before = dict(backend.documents)
        rows = registry.recovery_principals()
        self.assertEqual(rows, [{'principal_id': issued['principal_id'], 'agent': 'hermes',
                                 'deployment': 'main', 'workspace': 'recovery',
                                 'role': 'agent',
                                 'credentials': [{'id': issued['credential_id'],
                                                  'revoked_at': None}]}])
        self.assertEqual(backend.documents, before)
        self.assertNotIn(issued['token'], repr(rows))
        self.assertNotIn('token_hash', repr(rows))


SCOPE = {'namespace': 'team', 'workspace': 'recovery'}
SOURCE = {name: ('source-cluster', 'source-' + name) for name in
          ('authority', 'receipts', 'credentials', 'audit', 'bsc', 'documents')}
TARGET = {name: ('target-cluster', 'target-' + name) for name in SOURCE}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def manifest(*, extra=None):
    items = [
        {'sidecar': 'authority', 'id': 'memory-1', 'sha256': 'a' * 64, 'count': 1},
        {'sidecar': 'credentials', 'id': 'principal-1', 'sha256': 'b' * 64, 'count': 1},
        {'sidecar': 'audit', 'id': 'audit-chain', 'sha256': 'c' * 64, 'count': 2},
        {'sidecar': 'bsc', 'id': 'bsc-projection', 'sha256': 'd' * 64, 'count': 1},
        {'sidecar': 'documents', 'id': 'connector-1', 'sha256': 'e' * 64, 'count': 1},
        {'sidecar': 'receipts', 'id': 'receipt-1', 'sha256': 'f' * 64, 'count': 1},
    ]
    if extra:
        items.extend(extra)
    value = {'contract_version': CONTRACT_VERSION, 'scope': SCOPE,
             'source_identity': {key: list(value) for key, value in SOURCE.items()},
             'target_identity': {key: list(value) for key, value in TARGET.items()},
             'items': items}
    value['manifest_digest'] = digest(value)
    return value


class Fence:
    def __init__(self, fail_at=None):
        self.token = 'recovery-owner-token'
        self.checks = 0
        self.fail_at = fail_at

    def assert_held(self):
        self.checks += 1
        if self.fail_at is not None and self.checks >= self.fail_at:
            raise RuntimeError('writer fence lost')
        return True


class Registry:
    def __init__(self, principals, *, name):
        self.name = name
        self.principals = principals
        self.writes = []
        self.token_counter = 0

    def verify(self):
        return True

    def recovery_principals(self):
        return [dict(item) for item in self.principals]

    def provision(self, agent, deployment, workspace, role='agent'):
        self.token_counter += 1
        token = f'{self.name}-token-{self.token_counter}'
        record = {'principal_id': 'target-' + agent, 'agent': agent, 'deployment': deployment,
                  'workspace': workspace, 'role': role,
                  'credentials': [{'id': f'cred-{self.token_counter}', 'revoked_at': None}]}
        self.principals.append(record)
        self.writes.append(('provision', agent, deployment, role))
        return {'token': token, 'agent': agent, 'deployment': deployment, 'role': role}


class Audit:
    def __init__(self, events, *, name, valid=True):
        self.name = name
        self.events = list(events)
        self.valid = valid
        self.writes = []

    def verify(self):
        return {'valid': self.valid, 'event_count': len(self.events),
                'head_event_id': self.events[-1].get('event_id') if self.events else None,
                'head_hash': self.events[-1].get('entry_hash') if self.events else None}

    def read(self):
        return [dict(event) for event in self.events]

    def append(self, event):
        self.writes.append(dict(event))
        record = {'event_id': len(self.events) + 1, **event,
                  'entry_hash': digest(event)}
        self.events.append(record)
        return {'sequence': record['event_id'], 'entry_hash': record['entry_hash']}


class Receipt:
    def __init__(self, value):
        self.value = value

    def __eq__(self, other):
        return isinstance(other, Receipt) and self.value == other.value

    def __repr__(self):
        return f'Receipt({self.value!r})'


class Adapters:
    def __init__(self, *, audit_valid=True, fence=None, target_principals=None):
        self.source_credentials = Registry(
            [{'principal_id': 'principal-1', 'agent': 'hermes', 'deployment': 'main',
              'workspace': 'recovery', 'role': 'agent',
              'credentials': [{'id': 'source-cred', 'revoked_at': None}]},
             {'principal_id': 'principal-2', 'agent': 'hermes', 'deployment': 'admin',
              'workspace': 'recovery', 'role': 'admin',
              'credentials': [{'id': 'source-admin', 'revoked_at': None}]}], name='source')
        self.target_credentials = Registry(list(target_principals or []), name='target')
        self.source_audit = Audit([{'event_id': 1, 'request_id': 'one'},
                                   {'event_id': 2, 'request_id': 'two'}], name='source',
                                  valid=audit_valid)
        self.target_audit = Audit([], name='target')
        self.bsc_rows = [{'id': 'memory-1', 'sha256': 'a' * 64, 'content': 'Copper Orchid'}]
        self.bsc_receipt = {'status': 'rebuilt', 'count': 1, 'digest': digest(self.bsc_rows)}
        self.bsc_reads = 0
        self.document_receipt = {'status': 'resynced', 'count': 1, 'digest': '9' * 64}
        self.document_reads = 0
        self.receipt_plan = {'status': 'ready', 'items': 1}
        self.receipt_result = {'status': 'applied', 'created': 1, 'unchanged': 0}
        self.receipt_reads = 0
        self.fence = fence or Fence()

    def mapping(self):
        return {
            'credentials': {'source': self.source_credentials,
                            'target': self.target_credentials},
            'audit': {'source': self.source_audit, 'target': self.target_audit},
            'bsc': {'rows': lambda: [dict(row) for row in self.bsc_rows],
                    'rebuild': lambda rows: dict(self.bsc_receipt),
                    'readback': self._bsc_readback},
            'documents': {'resync': lambda: dict(self.document_receipt),
                          'readback': self._document_readback},
            'receipts': {'plan': lambda: dict(self.receipt_plan),
                         'apply': lambda planned: dict(self.receipt_result),
                         'readback': self._receipt_readback},
        }

    def _bsc_readback(self):
        self.bsc_reads += 1
        return dict(self.bsc_receipt)

    def _document_readback(self):
        self.document_reads += 1
        return dict(self.document_receipt)

    def _receipt_readback(self):
        self.receipt_reads += 1
        return dict(self.receipt_result)


class SidecarRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.adapters = Adapters()
        self.fence = self.adapters.fence
        self.planned = plan(fence=self.fence, source=SOURCE, target=TARGET,
                            manifest=manifest(), adapters=self.adapters.mapping())

    def test_plan_is_read_only_bounded_and_identity_bound(self):
        self.assertEqual(self.planned['contract_version'], CONTRACT_VERSION)
        self.assertEqual(self.planned['status'], 'ready')
        self.assertEqual(self.planned['manifest_digest'], manifest()['manifest_digest'])
        self.assertIs(self.planned['cross_index_atomicity'], False)
        self.assertIs(self.planned['staged_cutover'], True)
        self.assertEqual(self.adapters.target_credentials.writes, [])
        self.assertEqual(self.adapters.target_audit.writes, [])
        self.assertEqual(self.planned['stages'],
                         ['credentials', 'audit_genesis', 'bsc', 'documents', 'receipts'])

    def test_plan_refuses_missing_identity_manifest_or_adapter_before_writes(self):
        broken = {key: value for key, value in SOURCE.items() if key != 'audit'}
        with self.assertRaisesRegex(SidecarRecoveryRefused, 'sidecar identity'):
            plan(fence=self.fence, source=broken, target=TARGET, manifest=manifest(),
                 adapters=self.adapters.mapping())
        same = {**TARGET, 'audit': SOURCE['audit']}
        with self.assertRaisesRegex(SidecarRecoveryRefused, 'distinct'):
            plan(fence=self.fence, source=SOURCE, target=same, manifest=manifest(),
                 adapters=self.adapters.mapping())
        empty = manifest()
        empty['items'] = []
        empty['manifest_digest'] = digest({key: value for key, value in empty.items()
                                           if key != 'manifest_digest'})
        with self.assertRaisesRegex(SidecarRecoveryRefused, 'manifest'):
            plan(fence=self.fence, source=SOURCE, target=TARGET, manifest=empty,
                 adapters=self.adapters.mapping())
        missing = self.adapters.mapping()
        missing.pop('documents')
        with self.assertRaisesRegex(SidecarRecoveryRefused, 'document'):
            plan(fence=self.fence, source=SOURCE, target=TARGET, manifest=manifest(),
                 adapters=missing)
        tampered = manifest()
        tampered['manifest_digest'] = '0' * 64
        with self.assertRaisesRegex(SidecarRecoveryRefused, 'digest'):
            plan(fence=self.fence, source=SOURCE, target=TARGET, manifest=tampered,
                 adapters=self.adapters.mapping())
        self.assertEqual(self.adapters.target_credentials.writes, [])
        self.assertEqual(self.adapters.target_audit.writes, [])

    def test_plan_refuses_an_adapter_identity_that_differs_from_the_manifest(self):
        self.adapters.target_credentials._pin = ('other-cluster', 'other-index')
        with self.assertRaisesRegex(SidecarRecoveryRefused, 'identity does not match'):
            plan(fence=self.fence, source=SOURCE, target=TARGET, manifest=manifest(),
                 adapters=self.adapters.mapping())
        self.assertEqual(self.adapters.target_credentials.writes, [])

    def test_apply_stages_cutover_reissues_tokens_and_reads_back_every_sidecar(self):
        result = apply(self.planned, fence=self.fence, source=SOURCE, target=TARGET,
                       adapters=self.adapters.mapping())
        self.assertEqual(result['status'], 'applied')
        self.assertEqual([stage['stage'] for stage in result['stages']],
                         ['credentials', 'audit_genesis', 'bsc', 'documents', 'receipts'])
        self.assertEqual(self.adapters.source_credentials.writes, [])
        self.assertEqual(self.adapters.source_audit.writes, [])
        self.assertEqual(self.adapters.target_credentials.writes,
                         [('provision', 'hermes', 'main', 'agent'),
                          ('provision', 'hermes', 'admin', 'admin')])
        self.assertEqual(len(result['stages'][0]['tokens_issued']), 2)
        self.assertEqual(self.adapters.target_audit.writes[0]['operation'], 'recovery_genesis')
        self.assertEqual(self.adapters.target_audit.writes[0]['details']['source_manifest_sha256'],
                         self.planned['manifest_digest'])
        self.assertEqual(self.adapters.target_audit.writes[0]['details']['source_event_count'], 2)
        self.assertEqual(self.adapters.bsc_reads, 1)
        self.assertEqual(self.adapters.document_reads, 1)
        self.assertEqual(self.adapters.receipt_reads, 1)
        self.assertIs(result['cross_index_atomicity'], False)
        self.assertIs(result['source_read_only'], True)
        self.assertIs(result['resumable'], True)
        # Exact replay is a resumable no-op rather than duplicate target writes.
        replay = apply(self.planned, fence=self.fence, source=SOURCE, target=TARGET,
                       adapters=self.adapters.mapping(), prior_receipt=result)
        self.assertEqual(replay['status'], 'noop')
        self.assertEqual(len(self.adapters.target_credentials.writes), 2)
        self.assertEqual(len(self.adapters.target_audit.writes), 1)

    def test_lost_writer_fence_stops_before_later_sidecar_writes_and_resumes(self):
        self.fence.fail_at = 4  # after credentials, audit genesis and BSC preflight
        with self.assertRaises(SidecarRecoveryIncomplete) as caught:
            apply(self.planned, fence=self.fence, source=SOURCE, target=TARGET,
                  adapters=self.adapters.mapping())
        receipt = caught.exception.receipt
        self.assertEqual(receipt['status'], 'partial')
        self.assertEqual(self.adapters.document_receipt['status'], 'resynced')
        self.assertEqual(self.adapters.document_reads, 0)
        self.assertEqual(self.adapters.receipt_reads, 0)
        self.assertEqual(self.adapters.target_audit.writes[0]['operation'], 'recovery_genesis')
        self.fence.fail_at = None
        resumed = apply(self.planned, fence=self.fence, source=SOURCE, target=TARGET,
                        adapters=self.adapters.mapping(), prior_receipt=receipt)
        self.assertEqual(resumed['status'], 'applied')
        self.assertEqual(self.adapters.document_reads, 1)
        self.assertEqual(self.adapters.receipt_reads, 1)
        # Credentials were already completed: no duplicate token issuance.
        self.assertEqual(len(self.adapters.target_credentials.writes), 2)
        self.assertEqual(len(self.adapters.target_audit.writes), 1)

    def test_prerequisites_refuse_before_any_target_write(self):
        blocked = Adapters(audit_valid=False)
        with self.assertRaisesRegex(SidecarRecoveryRefused, 'audit'):
            apply(self.planned, fence=self.fence, source=SOURCE, target=TARGET,
                  adapters=blocked.mapping())
        self.assertEqual(blocked.target_credentials.writes, [])
        self.assertEqual(blocked.target_audit.writes, [])
        occupied = Adapters(target_principals=[
            {'principal_id': 'other', 'agent': 'other', 'deployment': 'main',
             'workspace': 'recovery', 'role': 'agent', 'credentials': []}])
        with self.assertRaisesRegex(SidecarRecoveryRefused, 'credential'):
            apply(self.planned, fence=self.fence, source=SOURCE, target=TARGET,
                  adapters=occupied.mapping())
        self.assertEqual(occupied.target_credentials.writes, [])
        self.assertEqual(occupied.target_audit.writes, [])

    def test_manifest_does_not_authorize_uninventoried_authority_rows(self):
        self.adapters.bsc_rows = [
            {'id': 'memory-1', 'sha256': 'a' * 64, 'content': 'Copper Orchid'},
            {'id': 'memory-2', 'sha256': 'b' * 64, 'content': 'Silent extra row'},
        ]
        with self.assertRaisesRegex(SidecarRecoveryRefused, 'authority row'):
            apply(self.planned, fence=self.fence, source=SOURCE, target=TARGET,
                  adapters=self.adapters.mapping())
        self.assertEqual(self.adapters.target_credentials.writes, [])
        self.assertEqual(self.adapters.target_audit.writes, [])


if __name__ == '__main__':
    unittest.main()
