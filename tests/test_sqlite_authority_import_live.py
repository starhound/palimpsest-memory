"""Opt-in import into a unique index on the identified disposable node."""
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.sqlite_authority_import import import_current_records
from palimpsest.sqlite_opensearch_migration import MigrationRefused, deterministic_id
from tests.test_sqlite_authority_import import ChangingEmbeddings
from tests.test_sqlite_opensearch_migration import source_db

PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT', '')


@unittest.skipUnless(PORT, 'disposable OpenSearch opt-in required')
class LiveImportTests(unittest.TestCase):
    def test_import_replay_and_authority_read(self):
        self.assertTrue(PORT.isascii() and PORT.isdecimal() and 1 <= int(PORT) <= 65535)
        index = 'palimpsest-import-' + uuid.uuid4().hex
        backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(PORT)}', index, 2)
        root = backend._request('GET', '/', root=True)
        self.assertEqual(root.get('cluster_name'), 'palimpsest-authority-contract-test')
        self.assertEqual(root.get('name'), 'disposable-contract-node')
        self.assertEqual(root.get('version', {}).get('distribution'), 'opensearch')
        provider = ChangingEmbeddings()
        authority = OpenSearchAuthority(backend, provider, 'synthetic-n', 'synthetic-w')
        created = backend._request('PUT', '', {'settings': {'index': {'knn': True,
            'knn.derived_source.enabled': False, 'number_of_replicas': 0}}, 'mappings': authority._mapping()})
        self.assertIs(created.get('acknowledged'), True)

        def delete_index():
            self.assertIs(backend._request('DELETE', '').get('acknowledged'), True)
            missing = backend._request('GET', '', allow_not_found=True)
            self.assertEqual(missing.get('status'), 404)

        self.addCleanup(delete_index)
        with tempfile.TemporaryDirectory() as tmp:
            source, checkpoint = Path(tmp) / 'source.db', Path(tmp) / 'checkpoint.json'
            source_db(source, [('m1', 'synthetic-n', 'synthetic-w', 'Copper Orchid', 'fixture', 'fact', 'active', '2026-01-01T00:00:00Z')])
            before = source.read_bytes()
            self.assertEqual(import_current_records(source, authority, checkpoint_path=checkpoint, dry_run=True)['planned_count'], 1)
            self.assertFalse(checkpoint.exists())
            write = authority._write

            def interrupt(*args):
                write(*args)
                raise OSError('lost acknowledgment')

            with patch.object(authority, '_write', side_effect=interrupt):
                with self.assertRaisesRegex(OSError, 'lost acknowledgment'):
                    import_current_records(source, authority, checkpoint_path=checkpoint)
            authority = OpenSearchAuthority(backend, provider, 'synthetic-n', 'synthetic-w')
            self.assertEqual(import_current_records(source, authority, checkpoint_path=checkpoint)['verified_count'], 1)
            self.assertEqual(provider.calls, 1)
            provider.failed = True
            self.assertEqual(import_current_records(source, authority, checkpoint_path=checkpoint)['remote_count'], 1)
            ident = deterministic_id('source-fixture-1', 'synthetic-n', 'synthetic-w', 'm1')
            self.assertEqual(authority.inspect(ident)['content'], 'Copper Orchid')
            previous = authority._read(ident)
            assert previous is not None
            authority._write(ident, {**previous['_source'], 'vector': [.8, .6]}, previous)
            with self.assertRaisesRegex(MigrationRefused, 'final readback mismatch'):
                import_current_records(source, authority, checkpoint_path=checkpoint)
            self.assertEqual(source.read_bytes(), before)
