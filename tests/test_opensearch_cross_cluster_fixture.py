import unittest
from typing import Any
from unittest.mock import Mock, call, patch

from tests.opensearch_cross_cluster_fixture import CrossClusterFixture, _Node


class CrossClusterFixtureTests(unittest.TestCase):
    def fixture(self) -> Any:
        fixture = CrossClusterFixture.__new__(CrossClusterFixture)
        fixture.case = self
        fixture.source, fixture.target = Mock(spec=_Node), Mock(spec=_Node)
        fixture.source.source, fixture.target.source = Mock(), Mock()
        fixture.source.source.index = 'source-index'
        fixture.target.source.index = 'target-index'
        fixture.repo_path = '/_snapshot/unique'
        fixture.snapshot_path = fixture.repo_path + '/point-in-time'
        fixture.location = '/private/unique'
        fixture.completed_snapshot = None
        fixture._cleanup_steps = []
        return fixture

    def test_restore_refuses_without_verified_source_snapshot(self):
        fixture = self.fixture()
        with self.assertRaises(AssertionError):
            fixture.restore()
        self.assertEqual(fixture.target.mock_calls, [])

    def test_restore_refuses_wrong_repository_or_snapshot(self):
        for defect in ('repository', 'snapshot'):
            with self.subTest(defect=defect):
                fixture = self.fixture()
                fixture.completed_snapshot = {'snapshot': 'point-in-time', 'uuid': 'expected'}
                fixture.target.cleanup = Mock()
                repo = {'type': 'fs', 'settings': {'location': fixture.location, 'readonly': 'true'}}
                if defect == 'repository':
                    repo['settings']['readonly'] = 'false'
                fixture.target.request.side_effect = [
                    {'acknowledged': True}, {'unique': repo},
                    {'snapshots': [{'snapshot': 'point-in-time', 'uuid': 'different'}]},
                ]
                with self.assertRaises(AssertionError):
                    fixture.restore()
                self.assertFalse(any(call.args[0] == 'POST' for call in fixture.target.request.call_args_list))

    def test_transfer_orders_registrations_and_cleanup(self):
        fixture = self.fixture()
        snapshot = {'snapshot': 'point-in-time', 'uuid': 'fixture-uuid', 'state': 'SUCCESS',
                    'indices': ['source-index'], 'include_global_state': False,
                    'shards': {'failed': 0, 'successful': 1, 'total': 1}}
        for node, readonly in ((fixture.source, 'false'), (fixture.target, 'true')):
            repo = {'type': 'fs', 'settings': {'location': fixture.location, 'readonly': readonly}}
            responses = [{'acknowledged': True}, {'unique': repo}]
            if node is fixture.source:
                responses += [{'snapshot': snapshot}, {'snapshots': [snapshot]}, {'snapshots': [snapshot]}]
            else:
                responses += [{'snapshots': [snapshot]}, {'snapshot': {**snapshot, 'indices': ['target-index']}}]
            node.request.side_effect = responses
        order = Mock()
        order.attach_mock(fixture.source.cleanup, 'source')
        order.attach_mock(fixture.target.cleanup, 'target')
        with patch('os.path.lexists', return_value=False):
            fixture.snapshot()
            fixture.target.request.assert_not_called()
            fixture.restore()
            fixture._cleanup()
        self.assertEqual(order.mock_calls, [
            call.target('/target-index', 'index_not_found_exception'),
            call.target(fixture.repo_path, 'repository_missing_exception'),
            call.source(fixture.snapshot_path, 'snapshot_missing_exception'),
            call.source(fixture.repo_path, 'repository_missing_exception'),
        ])
        for node, readonly in ((fixture.source, 'false'), (fixture.target, 'true')):
            self.assertEqual(node.request.call_args_list[0].args, (
                'PUT', fixture.repo_path + '?verify=true',
                {'type': 'fs', 'settings': {'location': fixture.location, 'readonly': readonly}},
            ))
            self.assertIs(node.request.call_args_list[2 if node is fixture.source else -1]
                          .args[2]['include_global_state'], False)

    def test_attribution_index_is_included_in_both_exact_index_lists(self):
        fixture = self.fixture()
        fixture.attribution_source, fixture.attribution_destination = Mock(), Mock()
        fixture.attribution_source.index = 'source-index-attribution'
        fixture.attribution_destination.index = 'target-index-attribution'
        self.assertEqual(fixture._indices(fixture.source), ['source-index', 'source-index-attribution'])
        self.assertEqual(fixture._indices(fixture.target), ['target-index', 'target-index-attribution'])

    def test_auxiliary_transfer_uses_exact_indices_and_tracks_both_targets(self):
        fixture = self.fixture()
        fixture.evidence_source, fixture.evidence_destination = Mock(), Mock()
        fixture.evidence_source.index = 'source-index-evidence'
        fixture.evidence_destination.index = 'target-index-evidence'
        snapshot = {'snapshot': 'point-in-time', 'uuid': 'fixture-uuid', 'state': 'SUCCESS',
                    'indices': ['source-index-evidence', 'source-index'], 'include_global_state': False,
                    'shards': {'failed': 0, 'successful': 2, 'total': 2}}
        fixture.source.request.side_effect = [
            {'snapshot': snapshot}, {'snapshots': [snapshot]}, {'snapshots': [snapshot]},
        ]
        with patch.object(fixture, '_register'):
            fixture.target.request.side_effect = [{'snapshots': [snapshot]}, {'snapshot': {
                **snapshot, 'indices': ['target-index-evidence', 'target-index'],
            }}]
            fixture.snapshot()
            fixture.restore()
        self.assertEqual(fixture.source.request.call_args_list[0].args[2]['indices'],
                         'source-index,source-index-evidence')
        self.assertEqual(fixture.target.request.call_args.args[2], {
            'indices': 'source-index,source-index-evidence', 'ignore_unavailable': False,
            'include_global_state': False, 'include_aliases': False, 'partial': False,
            'rename_pattern': '^source-index(-evidence)?$', 'rename_replacement': 'target-index$1',
            'index_settings': {'index.number_of_replicas': 0},
        })
        fixture._cleanup()
        self.assertEqual(fixture.target.cleanup.call_args_list, [
            call('/target-index-evidence', 'index_not_found_exception'),
            call('/target-index', 'index_not_found_exception'),
        ])

    def test_target_cleanup_failure_preserves_source_snapshot(self):
        fixture = self.fixture()
        fixture._cleanup_steps = [
            (fixture.source, fixture.snapshot_path, 'snapshot_missing_exception'),
            (fixture.target, fixture.repo_path, 'repository_missing_exception'),
            (fixture.target, '/target-index', 'index_not_found_exception'),
        ]
        fixture.target.cleanup.side_effect = [None, RuntimeError('target repository still present')]
        with self.assertRaisesRegex(RuntimeError, 'target repository still present'):
            fixture._cleanup()
        fixture.source.cleanup.assert_not_called()

    def test_target_index_cleanup_failure_still_attempts_sibling(self):
        for sibling_fails in (False, True):
            with self.subTest(sibling_fails=sibling_fails):
                fixture = self.fixture()
                fixture._cleanup_steps = [
                    (fixture.source, '/source-index-evidence', 'index_not_found_exception'),
                    (fixture.source, fixture.repo_path, 'repository_missing_exception'),
                    (fixture.source, fixture.snapshot_path, 'snapshot_missing_exception'),
                    (fixture.target, fixture.repo_path, 'repository_missing_exception'),
                    (fixture.target, '/target-index', 'index_not_found_exception'),
                    (fixture.target, '/target-index-evidence', 'index_not_found_exception'),
                ]
                primary = RuntimeError('target evidence absence not verified')
                fixture.target.cleanup.side_effect = [
                    primary, RuntimeError('target index absence not verified') if sibling_fails else None,
                ]
                with self.assertRaises(RuntimeError) as raised:
                    fixture._cleanup()
                self.assertIs(raised.exception, primary)
                self.assertEqual(fixture.target.cleanup.call_args_list, [
                    call('/target-index-evidence', 'index_not_found_exception'),
                    call('/target-index', 'index_not_found_exception'),
                ])
                self.assertEqual(fixture.source.mock_calls, [])

    def test_cleanup_stops_if_source_snapshot_identity_changed(self):
        fixture = self.fixture()
        fixture.completed_snapshot = {'snapshot': 'point-in-time', 'uuid': 'original'}
        fixture._cleanup_steps = [
            (fixture.source, '/source-index', 'index_not_found_exception'),
            (fixture.source, fixture.repo_path, 'repository_missing_exception'),
            (fixture.source, fixture.snapshot_path, 'snapshot_missing_exception'),
            (fixture.target, fixture.repo_path, 'repository_missing_exception'),
            (fixture.target, '/target-index', 'index_not_found_exception'),
        ]
        fixture.source.request.return_value = {
            'snapshots': [{'snapshot': 'point-in-time', 'uuid': 'replacement'}],
        }
        order = Mock()
        order.attach_mock(fixture.target.cleanup, 'target_cleanup')
        order.attach_mock(fixture.source.assert_cluster, 'source_identity')
        order.attach_mock(fixture.source.request, 'source_request')
        with self.assertRaisesRegex(AssertionError, 'source snapshot changed before cleanup'):
            fixture._cleanup()
        self.assertEqual(order.mock_calls, [
            call.target_cleanup('/target-index', 'index_not_found_exception'),
            call.target_cleanup(fixture.repo_path, 'repository_missing_exception'),
            call.source_identity(),
            call.source_request('GET', fixture.snapshot_path),
        ])
        fixture.source.cleanup.assert_not_called()

    def test_preflight_requires_distinct_cluster_uuids(self):
        fixture = self.fixture()
        fixture.source.cluster_uuid = fixture.target.cluster_uuid = 'same'
        with self.assertRaises(AssertionError):
            fixture.preflight()
        self.assertEqual(fixture.source.mock_calls + fixture.target.mock_calls, [])
