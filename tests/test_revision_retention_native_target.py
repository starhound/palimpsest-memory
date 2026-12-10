"""Native readback for the SQLite revision-retention migration contract.

The source-side plan alone cannot prove that a migrated authority holds the
same per-fact deadline and policy. These tests bind each SQLite correction
chain to the exact native record and revision, then require an authentic
authority identity and exact per-revision state readback before the migration
may be treated as represented.
"""
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.revision_retention_migration import (
    RetentionScopeRefused,
    native_plan,
    plan,
    read_native_target,
)
from palimpsest.service import Service
from palimpsest.sqlite_opensearch_migration import deterministic_id
from palimpsest.store import Store
from tests.retention_fixtures import repair_verified
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_revision_retention import FilteredFixture

_START = '2026-01-01T00:00:00Z'
_EDIT = '2026-02-01T00:00:00Z'
_DEADLINE = '2026-02-05T00:00:00Z'
_NAMESPACE = 'retention-native'
_WORKSPACE = 'w'


class NativeRetentionTargetTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0',
                                      'PALIMPSEST_LANGFUSE_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'memory.db'
        self.local = Store(self.path, namespace=_NAMESPACE, workspace=_WORKSPACE)
        self.service = Service(self.local)
        self.owner = Identity('owner', 'deploy', _WORKSPACE)
        self.backend = FilteredFixture()
        self.native = OpenSearchAuthority(self.backend, Embeddings(), _NAMESPACE, _WORKSPACE)
        self.native.initialize()

    def remember(self, content):
        row = self.service.dispatch('remember', {'content': content, 'source': 'user',
                                                 'visibility': 'private'}, principal=self.owner)
        repair_verified(self.service, row, self.owner)
        return row['id']

    def correct(self, ident, content):
        return self.service.dispatch('correct', {'id': ident, 'content': content,
                                                 'source': 'user'}, principal=self.owner)['id']

    def retain(self, ident, expires_at, policy='suppress'):
        self.service.dispatch('set_retention', {'fact_id': ident, 'expires_at': expires_at,
                                                'policy': policy}, principal=self.owner)

    def _native_chain(self, root, contents, policies):
        ident = deterministic_id(self.local.health()['database_identity'], _NAMESPACE,
                                 _WORKSPACE, root)
        row = self.native._active(contents[0], 'fixture', 'general', 1,
                                  hashlib.sha256(contents[0].encode()).hexdigest(),
                                  valid_from=_START)
        self.native._write(ident, row)
        for content in contents[1:]:
            self.native.correct(ident, content, 'fixture', self.native._read(ident)['_source']['revision'],
                                t_valid=_EDIT)
        for revision, (expires_at, policy) in policies.items():
            self.native.set_revision_retention(ident, revision, expires_at, policy,
                                               expected_revision=len(contents))
        return ident

    def test_native_plan_and_readback_bind_the_tip_only_boundary_exactly(self):
        root = self.remember('Copper Orchid migration root')
        tip = self.correct(root, 'Copper Orchid migration tip')
        self.retain(tip, _DEADLINE, 'suppress')
        report = plan(self.path, namespace=_NAMESPACE, workspace=_WORKSPACE)
        self.assertEqual(report['status'], 'refused')
        item, = report['boundaries']
        self.assertEqual(item['chain_order'], [root, tip])

        native_id = self._native_chain(root, ['Copper Orchid migration root',
                                              'Copper Orchid migration tip'],
                                       {2: (_DEADLINE, 'suppress')})
        native = native_plan(report, authority=self.native)
        self.assertEqual(native['target'], self.native.identity())
        self.assertEqual(native['plan_digest'], report['plan_digest'])
        native_item, = native['items']
        self.assertEqual(native_item['native_id'], native_id)
        self.assertEqual(native_item['revisions'],
                         [{'fact_id': root, 'revision': 1},
                          {'fact_id': tip, 'revision': 2, 'expires_at': _DEADLINE,
                           'policy': 'suppress'}])
        readback = read_native_target(native, self.native)
        self.assertEqual(readback['status'], 'verified')
        self.assertEqual(readback['native_plan_digest'], native['native_plan_digest'])
        self.assertEqual([(entry['fact_id'], entry['revision'], entry['status'])
                          for entry in readback['items'][0]['revisions']],
                         [(root, 1, 'none'), (tip, 2, 'pending')])

    def test_native_readback_refuses_a_divergent_deadline_policy_or_extra_policy(self):
        root = self.remember('Silver Orchid migration root')
        tip = self.correct(root, 'Silver Orchid migration tip')
        self.retain(tip, _DEADLINE, 'suppress')
        report = plan(self.path, namespace=_NAMESPACE, workspace=_WORKSPACE)
        self._native_chain(root, ['Silver Orchid migration root', 'Silver Orchid migration tip'],
                           {2: (_DEADLINE, 'suppress')})
        native = native_plan(report, authority=self.native)
        self.assertEqual(read_native_target(native, self.native)['status'], 'verified')

        stored = self.backend.documents[native['items'][0]['native_id']]['_source']
        stored['revision_retention'][0]['expires_at'] = '2026-03-09T00:00:00Z'
        stored['revision_expiry'] = ['2026-03-09T00:00:00Z']
        with self.assertRaisesRegex(RetentionScopeRefused, 'diverges'):
            read_native_target(native, self.native)
        stored['revision_retention'][0]['expires_at'] = _DEADLINE
        stored['revision_expiry'] = [_DEADLINE]
        stored['revision_retention'][0]['policy'] = 'delete'
        with self.assertRaisesRegex(RetentionScopeRefused, 'diverges'):
            read_native_target(native, self.native)

        stored['revision_retention'][0]['policy'] = 'suppress'
        stored['revision_retention'].append({
            'revision': 1, 'expires_at': _DEADLINE, 'policy': 'suppress', 'status': 'pending',
            'request_id': None, 'request_digest': None, 'updated_at': _START,
            'content_sha256': hashlib.sha256(b'Silver Orchid migration root').hexdigest()})
        stored['revision_expiry'] = [_DEADLINE, _DEADLINE]
        with self.assertRaisesRegex(RetentionScopeRefused, 'over-retention|diverges'):
            read_native_target(native, self.native)

    def test_native_plan_requires_the_authenticated_target_identity(self):
        root = self.remember('Ivory Heron migration root')
        self.retain(root, _DEADLINE, 'delete')
        identity = self.native.identity()
        self.assertEqual(set(identity), {'cluster_name', 'cluster_uuid', 'index', 'index_uuid'})
        report = plan(self.path, namespace=_NAMESPACE, workspace=_WORKSPACE,
                      target_identity={**identity, 'index_uuid': 'other'})
        with self.assertRaisesRegex(RetentionScopeRefused, 'identity'):
            native_plan(report, authority=self.native)
        report = plan(self.path, namespace=_NAMESPACE, workspace=_WORKSPACE,
                      target_identity=identity)
        self.assertEqual(native_plan(report, authority=self.native)['target'], identity)

    def test_native_readback_refuses_a_missing_record_or_wrong_chain_length(self):
        root = self.remember('Onyx Falcon migration root')
        tip = self.correct(root, 'Onyx Falcon migration tip')
        self.retain(tip, _DEADLINE, 'delete')
        report = plan(self.path, namespace=_NAMESPACE, workspace=_WORKSPACE)
        native = native_plan(report, authority=self.native)
        with self.assertRaisesRegex(RetentionScopeRefused, 'missing'):
            read_native_target(native, self.native)
        self._native_chain(root, ['Onyx Falcon migration root'], {})
        with self.assertRaisesRegex(RetentionScopeRefused, 'revision|chain'):
            read_native_target(native, self.native)

    def test_uniform_chain_exposes_order_and_native_revision_readback(self):
        root = self.remember('Cedar migration root')
        middle = self.correct(root, 'Cedar migration middle')
        tip = self.correct(middle, 'Cedar migration tip')
        self.retain(root, _DEADLINE, 'delete')
        self.retain(middle, _DEADLINE, 'delete')
        self.retain(tip, _DEADLINE, 'delete')
        report = plan(self.path, namespace=_NAMESPACE, workspace=_WORKSPACE)
        self.assertEqual(report['status'], 'representable')
        item, = report['items']
        self.assertEqual(item['chain_order'], [root, middle, tip])
        self._native_chain(root, ['Cedar migration root', 'Cedar migration middle',
                                  'Cedar migration tip'],
                           {1: (_DEADLINE, 'delete'), 2: (_DEADLINE, 'delete'),
                            3: (_DEADLINE, 'delete')})
        native = native_plan(report, authority=self.native)
        readback = read_native_target(native, self.native)
        self.assertEqual([(entry['fact_id'], entry['revision'], entry['policy'])
                          for entry in readback['items'][0]['revisions']],
                         [(root, 1, 'delete'), (middle, 2, 'delete'), (tip, 3, 'delete')])


if __name__ == '__main__':
    unittest.main()
