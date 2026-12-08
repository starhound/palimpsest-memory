"""Opt-in import into a unique index on the identified disposable node."""
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.research import ResearchLayer
from palimpsest.sqlite_authority_import import import_current_records
from palimpsest.sqlite_opensearch_migration import MigrationRefused, deterministic_id
from tests.test_sqlite_authority_import import ChangingEmbeddings, corrected_store
from tests.test_sqlite_opensearch_migration import source_db

PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT', '')


@unittest.skipUnless(PORT, 'disposable OpenSearch opt-in required')
class LiveImportTests(unittest.TestCase):
    def _disposable_import_authority(self, label, *, refresh_interval, historical_lexical=False):
        self.assertTrue(PORT.isascii() and PORT.isdecimal() and 1 <= int(PORT) <= 65535)
        index = f'palimpsest-import-{label}-' + uuid.uuid4().hex
        backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(PORT)}', index, 2)
        root = backend._request('GET', '/', root=True)
        self.assertEqual((root['cluster_name'], root['name'], root['version']['distribution']),
                         ('palimpsest-authority-contract-test', 'disposable-contract-node', 'opensearch'))
        provider = ChangingEmbeddings()
        authority = OpenSearchAuthority(backend, provider, 'synthetic-n', 'synthetic-w',
                                       historical_lexical=historical_lexical)
        self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)
        self.assertIs(backend._request('PUT', '', {'settings': {'index': {'knn': True,
            'knn.derived_source.enabled': False, 'number_of_replicas': 0, 'refresh_interval': refresh_interval}},
            'mappings': authority._mapping()})['acknowledged'], True)
        identity = backend._request('GET', '')[index]['settings']['index']['uuid']

        def cleanup():
            self.assertEqual(backend._request('GET', '/', root=True)['cluster_uuid'], root['cluster_uuid'])
            self.assertEqual(backend._request('GET', '')[index]['settings']['index']['uuid'], identity)
            self.assertIs(backend._request('DELETE', '')['acknowledged'], True)
            self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)

        self.addCleanup(cleanup)
        return backend, authority, provider

    def test_imported_historical_phrase_is_readable_through_authenticated_mcp(self):
        import uvicorn

        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        from palimpsest.authority_client import AuthorityClient
        from tests.test_authority_client import native_authority_listener

        backend, authority, provider = self._disposable_import_authority(
            'historical-lexical', refresh_interval='100ms', historical_lexical=True)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.db'
            checkpoint = Path(tmp) / 'checkpoint.json'
            store, root, middle, tip = corrected_store(source, authority.namespace, authority.workspace)
            snapshot = source.read_bytes()
            report = import_current_records(source, authority, checkpoint_path=checkpoint,
                                            allow_source_vector_cleanup=True)
            self.assertEqual((report['verified_count'], report['verified_revision_count']), (1, 3))
            ident = deterministic_id(store.health()['database_identity'], authority.namespace,
                                     authority.workspace, root['id'])
            native = backend._request('GET', '/_doc/' + ident)['_source']
            self.assertEqual(native['content'], tip['content'])
            self.assertEqual([row['content'] for row in native['temporal_history']],
                             [root['content'], middle['content']])

            legacy = OpenSearchAuthority(backend, provider, authority.namespace, authority.workspace)
            with self.assertRaises(ValueError):
                legacy.correct(ident, 'A legacy write must not alter the imported record', 'fixture', 3)
            self.assertEqual(backend._request('GET', '/_doc/' + ident)['_source'], native)

            reopened = OpenSearchAuthority(backend, provider, authority.namespace, authority.workspace,
                                           historical_lexical=True)
            calls = provider.calls
            self.assertEqual(import_current_records(source, reopened, checkpoint_path=checkpoint,
                                                   allow_source_vector_cleanup=True), report)
            self.assertEqual(provider.calls, calls)
            self.assertEqual(source.read_bytes(), snapshot)

            reader = 'r' * 32
            app = create_authority_app(reopened, AuthorityCredentials(reader, 'w' * 32, authority.workspace))
            with (native_authority_listener(app, uvicorn) as url,
                  patch('sqlite3.connect', side_effect=AssertionError('no SQLite fallback'))):
                client = AuthorityClient(url, authority.namespace, authority.workspace, reader)
                point = client.search_hybrid(root['content'], as_of='2026-01-02T00:00:00Z')
                interval = client.search_hybrid(middle['content'], overlap_start='2026-02-01T00:00:00Z',
                                                overlap_end='2026-03-01T00:00:00Z')
                for response, revision, content in ((point, 1, root['content']), (interval, 2, middle['content'])):
                    self.assertEqual(response['retrieval_status'], 'supported')
                    self.assertEqual([(row['id'], row['revision'], row['content']) for row in response['results']],
                                     [(ident, revision, content)])
                    self.assertNotIn('source_provenance', response)
                    self.assertNotIn('temporal_history', response['results'][0])
                self.assertEqual(client.search_hybrid(root['content'], as_of='2026-02-01T00:00:00Z')['results'], [])

    def test_fresh_apply_refuses_a_committed_but_unrefreshed_destination_row(self):
        backend, authority, provider = self._disposable_import_authority('unrefreshed', refresh_interval='-1')
        with tempfile.TemporaryDirectory() as tmp:
            source, checkpoint = Path(tmp) / 'source.db', Path(tmp) / 'checkpoint.json'
            source_db(source, [('m1', 'synthetic-n', 'synthetic-w', 'Copper Orchid', 'fixture',
                                'fact', 'active', '2026-01-01T00:00:00Z')])
            source_bytes = source.read_bytes()
            row = authority._active('Synthetic pre-existing record', 'fixture', 'fact', 1, 'b' * 64)
            provider.calls = 0
            path = '/_doc/' + 'a' * 64
            self.assertEqual(backend._request('PUT', path + '?refresh=false', row)['result'], 'created')
            existing = backend._request('GET', path)
            self.assertEqual(existing['_source'], row)
            self.assertEqual(backend._request('GET', '/_count')['count'], 0)
            with patch.object(backend, '_request', wraps=backend._request) as request:
                dry = import_current_records(source, authority, checkpoint_path=checkpoint, dry_run=True)
            self.assertEqual(dry['destination_preflight'], 'search_visible_empty_only')
            self.assertTrue(all(c.args[0] == 'GET' for c in request.call_args_list))
            self.assertEqual(backend._request('GET', '/_count')['count'], 0)
            with patch.object(backend, '_request', wraps=backend._request) as request:
                with self.assertRaisesRegex(MigrationRefused, 'destination must be empty'):
                    import_current_records(source, authority, checkpoint_path=checkpoint)
            self.assertEqual([c.args[:2] for c in request.call_args_list if c.args[0] != 'GET'],
                             [('POST', '/_refresh')])
            self.assertEqual(backend._request('GET', '/_count')['count'], 1)
            self.assertEqual(backend._request('GET', path), existing)
            self.assertEqual(source.read_bytes(), source_bytes)
            self.assertFalse(checkpoint.exists())
            self.assertEqual(provider.calls, 0)

    def test_tip_suppression_is_not_translated_to_record_wide_expiry(self):
        backend, authority, provider = self._disposable_import_authority('tip-suppress', refresh_interval='100ms')
        with tempfile.TemporaryDirectory() as tmp:
            source, checkpoint = Path(tmp) / 'source.db', Path(tmp) / 'checkpoint.json'
            store, root, middle, tip = corrected_store(source, 'synthetic-n', 'synthetic-w')
            plan = import_current_records(source, authority, dry_run=True, checkpoint_path=checkpoint,
                                          allow_source_vector_cleanup=True)
            self.assertEqual((plan['planned_count'], plan['planned_revision_count']), (1, 3))
            self.assertFalse(checkpoint.exists())

            cutoff = '2099-01-01T00:00:00Z'
            ResearchLayer(store).set_retention(tip['id'], cutoff, policy='suppress')
            frozen = source.read_bytes()
            provider.calls = 0
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run), patch.object(backend, '_request', wraps=backend._request) as request:
                    with self.assertRaisesRegex(MigrationRefused, 'outside.*migration scope'):
                        import_current_records(source, authority, dry_run=dry_run, checkpoint_path=checkpoint,
                                               allow_source_vector_cleanup=True)
                    request.assert_not_called()
                    self.assertEqual(provider.calls, 0)
                    self.assertFalse(checkpoint.exists())
                    self.assertEqual(source.read_bytes(), frozen)
            self.assertEqual(backend._request('GET', '/_count')['count'], 0)

            # Compare the tempting but inequivalent translation independently;
            # no import with retention configured is allowed to write this row.
            original = authority.remember(root['content'], 'source 1', t_valid='2026-01-01T00:00:00Z')
            corrected = authority.correct(original['id'], middle['content'], 'source 2', original['revision'],
                                           t_valid='2026-02-01T00:00:00Z')
            revised = authority.correct(original['id'], tip['content'], 'source 3', corrected['revision'],
                                         t_valid='2026-03-01T00:00:00Z')
            authority.set_retention(original['id'], cutoff, expected_revision=revised['revision'])
            for now, expected in (('2098-12-31T23:59:59Z', [(original['id'], 1)]), (cutoff, [])):
                with (self.subTest(now=now), patch.object(store, '_now', return_value=now),
                      patch('palimpsest.opensearch_authority._now', return_value=now)):
                    sqlite_rows = store.search_hybrid('copper orchid', as_of='2026-01-02T00:00:00Z')
                    self.assertEqual([row['id'] for row in sqlite_rows], [root['id']])
                    native_rows = authority.search('copper orchid', as_of='2026-01-02T00:00:00Z')
                    self.assertEqual([(row['id'], row['revision']) for row in native_rows], expected)
                    self.assertEqual([row['id'] for row in store.search_hybrid('copper orchid',
                        overlap_start='2026-01-02T00:00:00Z', overlap_end='2026-02-01T00:00:00Z')], [root['id']])
                    interval = authority.search('copper orchid', overlap_start='2026-01-02T00:00:00Z',
                                                overlap_end='2026-02-01T00:00:00Z')
                    self.assertEqual([(row['id'], row['revision']) for row in interval], expected)

    def test_resume_apply_refuses_unrefreshed_unrelated_row_before_filling_pending_hole(self):
        backend, authority, provider = self._disposable_import_authority('resume-unrefreshed', refresh_interval='1s')
        first, second = (deterministic_id('source-fixture-1', 'synthetic-n', 'synthetic-w', key)
                         for key in ('m1', 'm2'))
        with tempfile.TemporaryDirectory() as tmp:
            source, checkpoint = Path(tmp) / 'source.db', Path(tmp) / 'checkpoint.json'
            source_db(source, [(key, 'synthetic-n', 'synthetic-w', content, 'fixture',
                                'fact', 'active', '2026-01-01T00:00:00Z')
                               for key, content in [('m1', 'Copper Orchid'), ('m2', 'Silver Juniper')]])
            source_bytes = source.read_bytes()
            kwargs = {'checkpoint_path': checkpoint, 'batch_size': 2}
            request = backend._request

            def lose_create_response(method, path, *args, **options):
                response = request(method, path, *args, **options)
                if method == 'PUT' and path.startswith(f'/_create/{first}?'):
                    self.assertEqual(response['result'], 'created')
                    raise OSError('lost create response')
                return response

            with patch.object(backend, '_request', side_effect=lose_create_response):
                with self.assertRaisesRegex(OSError, '^lost create response$'):
                    import_current_records(source, authority, **kwargs)
            saved = checkpoint.read_bytes()
            state = json.loads(saved)
            self.assertEqual((state['cursor'], len(state['pending'])), (0, 2))
            committed = authority._read(first)
            assert committed is not None
            self.assertEqual(committed['_source'], state['pending'][0])
            self.assertIsNone(authority._read(second))
            self.assertEqual(provider.calls, 2)

            # Disable periodic refresh only while staging the unrelated row. The native
            # import writes on either side of this use their normal wait-for-refresh path.
            self.assertIs(request('PUT', '/_settings', {'index': {'refresh_interval': '-1'}})['acknowledged'], True)
            unrelated = 'a' * 64
            self.assertNotIn(unrelated, (first, second))
            path = '/_doc/' + unrelated
            row = authority._active('Synthetic unrelated record', 'fixture', 'fact', 1, 'b' * 64)
            self.assertEqual(request('PUT', path + '?refresh=false', row)['result'], 'created')
            existing = request('GET', path)
            self.assertEqual(existing['_source'], row)
            self.assertEqual(request('GET', '/_count')['count'], 1)

            resumed = OpenSearchAuthority(backend, provider, 'synthetic-n', 'synthetic-w')
            with (patch.object(provider, 'embed', side_effect=AssertionError('no re-embedding')) as embed,
                  patch.object(resumed, '_write', wraps=resumed._write) as write):
                with (patch.object(backend, '_request', wraps=request) as refusal_requests,
                      patch('palimpsest.sqlite_authority_import._save') as save):
                    with self.assertRaisesRegex(MigrationRefused, '^destination count does not match reconciled import rows$'):
                        import_current_records(source, resumed, **kwargs)
                save.assert_not_called()
                write.assert_not_called()
                self.assertEqual([c.args[:2] for c in refusal_requests.call_args_list if c.args[0] != 'GET'],
                                 [('POST', '/_refresh')])
                self.assertEqual(checkpoint.read_bytes(), saved)
                self.assertEqual(source.read_bytes(), source_bytes)
                self.assertEqual(request('GET', '/_count')['count'], 2)
                self.assertEqual(request('GET', path), existing)
                self.assertEqual(resumed._read(first), committed)
                self.assertIsNone(resumed._read(second))

                # Test-only removal, pinned to this index and the exact fixture row.
                resumed.verify()
                delete = f'{path}?refresh=true&if_seq_no={existing["_seq_no"]}&if_primary_term={existing["_primary_term"]}'
                self.assertEqual(request('DELETE', delete)['result'], 'deleted')
                self.assertIsNone(resumed._read(unrelated))
                self.assertEqual(request('GET', '/_count')['count'], 1)
                self.assertIs(request('PUT', '/_settings', {'index': {'refresh_interval': '1s'}})['acknowledged'], True)
                report = import_current_records(source, resumed, **kwargs)
                write.assert_called_once_with(second, state['pending'][1])
                embed.assert_not_called()
            self.assertEqual((report['status'], report['verified_count'], report['remote_count']), ('verified', 2, 2))
            self.assertEqual(json.loads(checkpoint.read_bytes()), {**state, 'cursor': 2, 'pending': []})
            self.assertEqual(resumed._read(first), committed)
            filled = resumed._read(second)
            assert filled is not None
            self.assertEqual(filled['_source'], state['pending'][1])
            self.assertEqual(source.read_bytes(), source_bytes)

    def test_import_preserves_correction_events_and_interval_queries(self):
        from adapters.opensearch_revision_mcp import correction_history
        from tests.test_opensearch_authority import Embeddings

        self.assertEqual(PORT, '19273')
        backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', 'palimpsest-import-chain-' + uuid.uuid4().hex, 2)
        cluster = backend._request('GET', '/', root=True)
        self.assertEqual((cluster['cluster_name'], cluster['name'], cluster['version']['distribution']),
                         ('palimpsest-authority-contract-test', 'disposable-contract-node', 'opensearch'))
        authority = OpenSearchAuthority(backend, Embeddings(), 'n', 'w')
        self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)
        self.assertIs(backend._request('PUT', '', {'settings': {'index': {'knn': True,
            'knn.derived_source.enabled': False, 'number_of_replicas': 0}}, 'mappings': authority._mapping()})['acknowledged'], True)

        def cleanup():
            self.assertEqual(backend._request('GET', '/', root=True)['cluster_uuid'], cluster['cluster_uuid'])
            self.assertIs(backend._request('DELETE', '')['acknowledged'], True)
            self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)

        self.addCleanup(cleanup)
        with tempfile.TemporaryDirectory() as tmp:
            source, checkpoint = Path(tmp) / 'source.db', Path(tmp) / 'checkpoint.json'
            store, root, middle, leaf = corrected_store(source)
            ident = deterministic_id(store.health()['database_identity'], 'n', 'w', root['id'])
            frozen = source.read_bytes()
            kwargs = {'checkpoint_path': checkpoint, 'allow_source_vector_cleanup': True}
            dry = import_current_records(source, authority, dry_run=True, **kwargs)
            self.assertEqual((dry['planned_count'], dry['planned_revision_count']), (1, 3))
            self.assertFalse(checkpoint.exists())
            apply = import_current_records(source, authority, **kwargs)
            self.assertEqual((apply['verified_count'], apply['verified_revision_count'], apply['remote_count']), (1, 3, 1))
            reopened = OpenSearchAuthority(backend, Embeddings(), 'n', 'w')
            self.assertEqual(import_current_records(source, reopened, **kwargs), apply)
            self.assertEqual(source.read_bytes(), frozen)
            self.assertEqual(reopened.inspect(ident)['content'], leaf['content'])
            events = correction_history(reopened, ident)['events']
            self.assertEqual([event['request_id'] for event in events], ['correction 1', 'correction 2'])
            self.assertEqual([event['event_id'] for event in events],
                             [row['correction_event_id'].replace('-', '') for row in (middle, leaf)])
            point = reopened.search('copper orchid', as_of='2026-02-01T00:00:00Z')
            self.assertEqual([(r['id'], r['revision']) for r in point], [(ident, 2)])
            interval = reopened.search('copper orchid', overlap_start='2026-01-02T00:00:00Z',
                                      overlap_end='2026-02-01T00:00:00Z')
            self.assertEqual([(r['id'], r['revision']) for r in interval], [(ident, 1)])

    def test_import_preserves_submillisecond_interval_edges_on_live_authority(self):
        self.assertEqual(PORT, '19273')
        index = 'palimpsest-import-precision-' + uuid.uuid4().hex
        backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', index, 2)
        cluster = backend._request('GET', '/', root=True)
        self.assertEqual((cluster['cluster_name'], cluster['name'], cluster['version']['distribution']),
                         ('palimpsest-authority-contract-test', 'disposable-contract-node', 'opensearch'))
        provider = ChangingEmbeddings()
        authority = OpenSearchAuthority(backend, provider, 'n', 'w')
        self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)
        identity = None

        def cleanup():
            self.assertEqual(backend._request('GET', '/', root=True)['cluster_uuid'], cluster['cluster_uuid'])
            current = backend._request('GET', '', allow_not_found=True)
            if current.get('status') == 404:
                return
            self.assertIsNotNone(identity)
            self.assertEqual(authority._check_mapping(current)[0], identity)
            self.assertIs(backend._request('DELETE', '')['acknowledged'], True)
            self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)

        self.addCleanup(cleanup)
        self.assertIs(backend._request('PUT', '', {'settings': {'index': {'knn': True,
            'knn.derived_source.enabled': False, 'number_of_replicas': 0}}, 'mappings': authority._mapping()})['acknowledged'], True)
        identity, _ = authority._check_mapping(backend._request('GET', ''))
        with tempfile.TemporaryDirectory() as tmp:
            source, checkpoint = Path(tmp) / 'source.db', Path(tmp) / 'checkpoint.json'
            start = '2026-02-01T00:00:00.123001Z'
            end = '2026-02-01T00:00:00.123003Z'
            source_db(source, [('m1', 'n', 'w', 'Copper Orchid', 'fixture', 'fact', 'active',
                                '2026-01-01T00:00:00.123001Z')])
            refused = source.read_bytes()
            with patch.object(backend, '_request', wraps=backend._request) as request:
                for dry_run in (True, False):
                    with self.subTest(dry_run=dry_run), self.assertRaisesRegex(
                        MigrationRefused, r'^active created_at has sub-millisecond precision in indexed updated_at$'
                    ):
                        import_current_records(source, authority, checkpoint_path=checkpoint, dry_run=dry_run)
                request.assert_not_called()
            self.assertFalse(checkpoint.exists())
            self.assertEqual(provider.calls, 0)
            self.assertEqual(source.read_bytes(), refused)
            self.assertEqual(backend._request('GET', '/_count')['count'], 0)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute('UPDATE memories SET created_at=?,t_valid=?,t_invalid=? WHERE id=?',
                           ('2026-01-01T00:00:00.123000Z', start, end, 'm1'))
            frozen = source.read_bytes()
            report = import_current_records(source, authority, checkpoint_path=checkpoint)
            self.assertEqual(report['verified_count'], 1)
            ident = deterministic_id('source-fixture-1', 'n', 'w', 'm1')
            saved = backend._request('GET', '/_doc/' + ident)['_source']
            self.assertEqual((saved['valid_from'], saved['valid_to']), (start, end))
            for point, expected in (('2026-02-01T00:00:00.123000Z', []), (start, [ident]),
                                    ('2026-02-01T00:00:00.123002Z', [ident]), (end, [])):
                with self.subTest(point=point):
                    self.assertEqual([row['id'] for row in authority.search('Copper Orchid', as_of=point)], expected)
            for low, high, expected in (('2026-02-01T00:00:00.123000Z', start, []),
                                        (start, end, [ident]),
                                        (end, '2026-02-01T00:00:00.123004Z', [])):
                with self.subTest(low=low, high=high):
                    rows = authority.search('Copper Orchid', overlap_start=low, overlap_end=high)
                    self.assertEqual([row['id'] for row in rows], expected)
            self.assertEqual(source.read_bytes(), frozen)

    def test_resume_refuses_real_unprepared_row_before_repairing_pending_hole(self):
        self.assertEqual(PORT, '19273')
        index = 'palimpsest-import-resume-' + uuid.uuid4().hex
        backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', index, 2)
        root = backend._request('GET', '/', root=True)
        self.assertEqual((root['cluster_name'], root['name'], root['version']['distribution']),
                         ('palimpsest-authority-contract-test', 'disposable-contract-node', 'opensearch'))
        self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)
        provider = ChangingEmbeddings()
        authority = OpenSearchAuthority(backend, provider, 'synthetic-n', 'synthetic-w')
        identity = None

        def cleanup():
            self.assertEqual(backend._request('GET', '/', root=True)['cluster_uuid'], root['cluster_uuid'])
            row = backend._request('GET', '', allow_not_found=True)
            if row.get('status') == 404:
                return
            actual, _ = authority._check_mapping(row)
            self.assertIsNotNone(identity, 'cleanup refused: fixture index identity was never pinned')
            self.assertEqual(actual, identity)
            self.assertIs(backend._request('DELETE', '')['acknowledged'], True)
            self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)

        self.addCleanup(cleanup)
        self.assertIs(backend._request('PUT', '', {'settings': {'index': {'knn': True,
            'knn.derived_source.enabled': False, 'number_of_replicas': 0}},
            'mappings': authority._mapping()})['acknowledged'], True)
        identity, _ = authority._check_mapping(backend._request('GET', ''))
        first, second = (deterministic_id('source-fixture-1', 'synthetic-n', 'synthetic-w', key)
                         for key in ('m1', 'm2'))
        with tempfile.TemporaryDirectory() as tmp:
            source, checkpoint = Path(tmp) / 'source.db', Path(tmp) / 'checkpoint.json'
            source_db(source, [(key, 'synthetic-n', 'synthetic-w', content, 'fixture',
                                'fact', 'active', '2026-01-01T00:00:00Z')
                               for key, content in [('m1', 'Copper Orchid'), ('m2', 'Silver Juniper')]])
            source_bytes = source.read_bytes()
            kwargs = {'checkpoint_path': checkpoint, 'batch_size': 1}
            with patch.object(authority, '_write', side_effect=OSError('interrupted before first write')):
                with self.assertRaisesRegex(OSError, 'interrupted before first write'):
                    import_current_records(source, authority, **kwargs)
            saved = checkpoint.read_bytes()
            self.assertIsNone(authority._read(first))
            conflict = authority._active('Synthetic unprepared record', 'fixture', 'fact', 1, 'b' * 64)
            authority._write(second, conflict)
            existing = authority._read(second)
            self.assertIsNotNone(existing)
            provider.failed = True
            previous_calls = provider.calls
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run), \
                        patch.object(backend, '_request', wraps=backend._request) as request:
                    with self.assertRaisesRegex(MigrationRefused, 'record has no prepared import row'):
                        import_current_records(source, authority, dry_run=dry_run, **kwargs)
                    self.assertTrue(all(call.args[0] == 'GET' for call in request.call_args_list))
                self.assertEqual(checkpoint.read_bytes(), saved)
                self.assertIsNone(authority._read(first))
                self.assertEqual(authority._read(second), existing)
                self.assertEqual(provider.calls, previous_calls)
            self.assertEqual(source.read_bytes(), source_bytes)

    def test_completed_import_replay_refuses_unrefreshed_unrelated_row(self):
        backend, authority, provider = self._disposable_import_authority('completed-unrefreshed', refresh_interval='1s')
        ident = deterministic_id('source-fixture-1', 'synthetic-n', 'synthetic-w', 'm1')
        unrelated = 'a' * 64
        self.assertNotEqual(ident, unrelated)
        with tempfile.TemporaryDirectory() as tmp:
            source, checkpoint = Path(tmp) / 'source.db', Path(tmp) / 'checkpoint.json'
            source_db(source, [('m1', 'synthetic-n', 'synthetic-w', 'Copper Orchid', 'fixture',
                                'fact', 'active', '2026-01-01T00:00:00Z')])
            source_bytes = source.read_bytes()
            report = import_current_records(source, authority, checkpoint_path=checkpoint)
            self.assertEqual((report['status'], report['remote_count']), ('verified', 1))
            before = checkpoint.read_bytes()
            committed = authority._read(ident)
            self.assertIsNotNone(committed)

            self.assertIs(backend._request('PUT', '/_settings', {'index': {'refresh_interval': '-1'}})['acknowledged'], True)
            row = authority._active('Synthetic unrelated record', 'fixture', 'fact', 1, 'b' * 64)
            self.assertEqual(backend._request('PUT', f'/_doc/{unrelated}?refresh=false', row)['result'], 'created')
            existing = authority._read(unrelated)
            self.assertIsNotNone(existing)
            self.assertEqual(backend._request('GET', '/_count')['count'], 1)

            reopened = OpenSearchAuthority(backend, provider, 'synthetic-n', 'synthetic-w')
            with (patch.object(provider, 'embed', side_effect=AssertionError('no re-embedding')) as embed,
                  patch.object(reopened, '_write', side_effect=AssertionError('no import writes')) as write):
                with self.assertRaisesRegex(MigrationRefused, '^destination count does not match source scope$'):
                    import_current_records(source, reopened, checkpoint_path=checkpoint)
                embed.assert_not_called()
                write.assert_not_called()
            self.assertEqual(backend._request('GET', '/_count')['count'], 2)
            self.assertEqual(reopened._read(unrelated), existing)
            self.assertEqual(reopened._read(ident), committed)
            self.assertEqual(checkpoint.read_bytes(), before)
            self.assertEqual(source.read_bytes(), source_bytes)

    def test_resume_refuses_contradictory_pending_miss_without_creating(self):
        backend, authority, provider = self._disposable_import_authority('contradictory-miss', refresh_interval='1s')
        with tempfile.TemporaryDirectory() as tmp:
            source, checkpoint = Path(tmp) / 'source.db', Path(tmp) / 'checkpoint.json'
            source_db(source, [('m1', 'synthetic-n', 'synthetic-w', 'Copper Orchid', 'fixture', 'fact',
                                'active', '2026-01-01T00:00:00Z')])
            before = source.read_bytes()
            ident = deterministic_id('source-fixture-1', 'synthetic-n', 'synthetic-w', 'm1')
            path = '/_doc/' + ident
            with patch.object(authority, '_write', side_effect=OSError('interrupted before indexing')):
                with self.assertRaisesRegex(OSError, 'interrupted before indexing'):
                    import_current_records(source, authority, checkpoint_path=checkpoint)
            saved = checkpoint.read_bytes()
            calls = provider.calls
            request = backend._request
            self.assertEqual(request('GET', path, allow_not_found=True),
                             {'_index': backend.index, '_id': ident, 'found': False})

            def contradictory(method, route, *args, **kwargs):
                response = request(method, route, *args, **kwargs)
                if method == 'GET' and route == path:
                    self.assertIs(response['found'], False)
                    return {**response, 'fields': {}}
                return response

            with patch.object(backend, '_request', side_effect=contradictory), \
                 patch.object(authority, '_write', side_effect=AssertionError('unexpected create')) as write:
                with self.assertRaisesRegex(RuntimeError, 'invalid OpenSearch authority readback'):
                    import_current_records(source, authority, checkpoint_path=checkpoint)
                write.assert_not_called()
            self.assertEqual(checkpoint.read_bytes(), saved)
            self.assertIs(request('GET', path, allow_not_found=True)['found'], False)
            with patch.object(authority, '_write', wraps=authority._write) as write:
                result = import_current_records(source, authority, checkpoint_path=checkpoint)
                self.assertEqual(result['verified_count'], 1)
                self.assertEqual(import_current_records(source, authority, checkpoint_path=checkpoint), result)
                self.assertEqual(write.call_count, 1)
            self.assertEqual(authority.inspect(ident)['content'], 'Copper Orchid')
            self.assertEqual(provider.calls, calls)
            self.assertEqual(source.read_bytes(), before)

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
