"""The strict recovery fixture verifies its separate failure domain."""

import os
import unittest
from unittest.mock import patch

from tests.opensearch_restore_fixture import RestoreFixture


class RestoreIsolationTests(unittest.TestCase):
    @patch.dict(os.environ, {'PALIMPSEST_REQUIRE_ISOLATED_RESTORE': '1'})
    def test_strict_mode_refuses_the_crud_address_before_network_access(self):
        with patch.object(RestoreFixture, 'request') as request:
            with self.assertRaisesRegex(AssertionError, 'separate restore node'):
                RestoreFixture(self, '19273', '127.0.0.1')
            request.assert_not_called()

    @patch.dict(os.environ, {'PALIMPSEST_REQUIRE_ISOLATED_RESTORE': '1'})
    def test_distinct_node_names_do_not_substitute_for_distinct_cluster_uuids(self):
        root = {'name': 'disposable-restore-node', 'cluster_name': 'palimpsest-authority-contract-test',
                'cluster_uuid': 'fixture-shared-cluster', 'version': {'distribution': 'opensearch'}}
        with (patch.object(RestoreFixture, 'request', return_value=root) as restore,
              patch('tests.opensearch_restore_fixture.NativeOpenSearchVectorStore._request',
                    return_value={**root, 'name': 'disposable-contract-node'}) as crud):
            with self.assertRaisesRegex(AssertionError, 'distinct UUIDs'):
                RestoreFixture(self, '19273', '127.0.0.2')
            restore.assert_called_once_with('GET', '/')
            crud.assert_called_once_with('GET', '/', root=True)