"""Native service contracts using only synthetic memory and embeddings."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from contracts.operations import (
    AuthorizationError,
    ContractError,
    ContractPermissionError,
    MissingArgument,
    UnknownOperation,
    UnsupportedArgument,
)
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
from palimpsest.opensearch_service import (
    AuthorityPrincipal,
    AuthorityUnavailable,
    OpenSearchService,
    RevisionConflict,
)
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
from tests.test_opensearch_literal_bsc import SearchFixture
from tests.test_opensearch_retention_receipt import ReceiptFixture

_NAMESPACE, _WORKSPACE = 'service-contract', 'synthetic'
_READ = AuthorityPrincipal(_NAMESPACE, _WORKSPACE, 'read')
_WRITE = AuthorityPrincipal(_NAMESPACE, _WORKSPACE, 'write', principal_id='fixture-writer')
_CREATE = {'content': 'Copper Orchid is a synthetic project.', 'source': 'fixture',
           'request_id': 'fixture-create', 't_valid': '2024-01-01T00:00:00Z'}


def _exercise_lifecycle(test, service, reopen):
    def read(operation, **args):
        return service.dispatch(operation, args, principal=_READ)

    def write(operation, **args):
        return service.dispatch(operation, args, principal=_WRITE)

    health = read('memory_health')
    test.assertEqual((health['memory_backend'], health['authoritative'], health['credential_role']),
                     ('opensearch', True, 'read'))
    test.assertEqual((health['namespace'], health['workspace']), (_NAMESPACE, _WORKSPACE))
    created = write('memory_remember', **_CREATE)
    ident = created['id']
    test.assertEqual(created['revision'], 1)
    fresh = reopen()
    test.assertEqual(fresh.dispatch('remember', _CREATE, principal=_WRITE), created)
    test.assertEqual(fresh.dispatch('inspect', {'id': ident}, principal=_READ)['content'], _CREATE['content'])
    test.assertEqual(read('browse', limit=1, offset=0), {'results': [created], 'next_offset': None})
    match = read('search_hybrid', query='Copper Orchid', limit=20, prefetch=True)
    test.assertEqual(match['retrieval_status'], 'supported')
    test.assertEqual([row['id'] for row in match['results']], [ident])
    test.assertEqual(match['retrieval_metadata_version'], 'opensearch-authority-v1')
    updated = write('correct', id=ident, content='Copper Orchid revised fixture.', source='correction',
                    expected_revision=1, t_valid='2024-02-01T00:00:00Z')
    test.assertEqual((updated['id'], updated['revision']), (ident, 2))
    test.assertEqual([row['revision'] for row in read('inspect', id=ident)['history']], [1])
    historical = read('search_hybrid', query='Copper Orchid', as_of='2024-01-15T00:00:00Z')
    test.assertEqual([row['revision'] for row in historical['results']], [1])
    with test.assertRaises(RevisionConflict):
        write('forget', id=ident, expected_revision=1)
    test.assertEqual(read('inspect', id=ident)['revision'], 2)
    test.assertEqual(write('forget', id=ident, expected_revision=2),
                     {'id': ident, 'status': 'deleted', 'revision': 3})
    with test.assertRaises(ContractError):
        read('inspect', id=ident)
    with test.assertRaises(ContractError):
        write('remember', **_CREATE)
    empty = read('search_hybrid', query='Copper Orchid')
    test.assertEqual((empty['results'], empty['retrieval_status'], empty['abstention_reason']),
                     ([], 'insufficient_evidence', 'no_eligible_evidence'))
    test.assertEqual(read('search_hybrid', query='Copper Orchid', as_of='2024-01-15T00:00:00Z')['results'], [])
    test.assertEqual(read('browse')['results'], [])
    usage = read('usage')
    counts = usage['windows']['since_start']
    test.assertEqual(counts['prefetch']['ok'], 1)
    test.assertEqual(counts['search']['empty'], 2)
    test.assertEqual(counts['forget']['errors'], 1)
    test.assertNotIn(ident, json.dumps(usage))
    return ident


def _exercise_correction(test, service, reopen):
    ident = service.dispatch('remember', {**_CREATE, 'request_id': 'correction-create'}, _WRITE)['id']
    args = {'id': ident, 'content': 'Copper Orchid changed.', 'source': 'correction',
            'expected_revision': 1, 'request_id': ' synthetic/correction ', 't_valid': '2024-02-01T00:00:00Z'}
    writer = AuthorityPrincipal(_NAMESPACE, _WORKSPACE, 'write', principal_id='synthetic-writer')
    other = AuthorityPrincipal(_NAMESPACE, _WORKSPACE, 'write', principal_id='other-writer')
    corrected = service.dispatch('memory_correct', args, writer)
    fresh = reopen()
    test.assertEqual(fresh.dispatch('correct', args, writer), corrected)
    with test.assertRaises(RevisionConflict):
        fresh.dispatch('correct', args, other)
    with test.assertRaises(RevisionConflict):
        fresh.dispatch('correct', {**args, 'content': 'different'}, writer)
    history = fresh.dispatch('memory_correction_history', {'id': ident, 'limit': 1}, _READ)
    test.assertEqual((history['contract_version'], history['fact_id'], history['chain_root']),
                     ('correction-lineage-v1', ident, ident))
    test.assertEqual((history['event_count'], history['truncated']), (1, False))
    event, = history['events']
    test.assertEqual((event['actor'], event['request_id']), ('synthetic-writer', args['request_id']))
    fresh.dispatch('correct', {**args, 'content': 'Copper Orchid changed again.', 'expected_revision': 2,
                               'request_id': 'second-correction', 't_valid': '2024-03-01T00:00:00Z'}, writer)
    with test.assertRaises(RevisionConflict):
        fresh.dispatch('correct', args, writer)
    bounded = fresh.dispatch('correction_history', {'id': ident, 'limit': 1}, _READ)
    test.assertEqual((bounded['event_count'], bounded['truncated']), (2, True))
    test.assertEqual([item['event_id'] for item in bounded['events']], [event['event_id']])
    fresh.dispatch('forget', {'id': ident, 'expected_revision': 3}, writer)
    with test.assertRaises(ContractError):
        fresh.dispatch('correction_history', {'id': ident}, _READ)


def _exercise_retention(test, service, reopen):
    args = {**_CREATE, 'request_id': 'retention-create'}
    ident = service.dispatch('remember', args, _WRITE)['id']
    expiry = '2024-03-01T00:00:00Z'
    test.assertEqual(service.dispatch('memory_set_retention', {'id': ident, 'expires_at': expiry,
                                                               'expected_revision': 1}, _WRITE),
                     {'id': ident, 'expires_at': expiry, 'revision': 2})
    preview = service.dispatch('memory_retention_preview', {'now': '2024-03-02T00:00:00Z'}, _READ)
    test.assertEqual(preview['items'], [{'id': ident, 'expires_at': expiry, 'revision': 2}])
    execute = {key: preview[key] for key in ('now', 'policy_version', 'preview_hash')}
    execute.update(confirmed=True, request_id=' synthetic/retention ')
    applied = {'status': 'applied', 'request_id': execute['request_id'], 'counts': {'tombstoned': 1}}
    test.assertEqual(service.dispatch('memory_retention_execute', execute, _WRITE), applied)
    fresh = reopen()
    test.assertEqual(fresh.dispatch('retention_execute', execute, _WRITE), applied)
    receipt = fresh.dispatch('memory_retention_receipt', {'request_id': execute['request_id']}, _READ)
    test.assertEqual((receipt['status'], receipt['counts'], receipt['receipts']),
                     ('applied', {'tombstoned': 1, 'expected': 1}, [{'id': ident, 'expires_at': expiry, 'revision': 3}]))
    test.assertNotIn(args['content'], json.dumps(receipt))


class OpenSearchServiceTests(unittest.TestCase):
    def setUp(self):
        self.backend, self.embedder = OpenSearchFixture(), Embeddings()
        self.authority = self.make_authority()
        self.authority.initialize()
        self.service = OpenSearchService(self.authority)

    def make_authority(self):
        return OpenSearchAuthority(self.backend, self.embedder, _NAMESPACE, _WORKSPACE)

    def test_health_reports_only_the_verified_generation(self):
        self.assertEqual(self.service.dispatch('health', {}, _READ)['schema'], 'palimpsest-authority-v1')
        backend = OpenSearchFixture()
        authority = OpenSearchAuthority(backend, self.embedder, _NAMESPACE, _WORKSPACE, operational=True)
        authority.initialize()
        service = OpenSearchService(authority)
        self.assertEqual(service.dispatch('health', {}, _READ)['schema'], 'palimpsest-authority-v2')
        backend.mapping['_meta']['schema'] = 'palimpsest-authority-v1'
        with self.assertRaises(AuthorityUnavailable):
            service.dispatch('health', {}, _READ)

    def test_core_lifecycle_without_sqlite(self):
        with patch('sqlite3.connect', side_effect=AssertionError('must not open SQLite')):
            service = OpenSearchService(self.make_authority())
            ident = _exercise_lifecycle(self, service, lambda: OpenSearchService(self.make_authority()))
            self.assertEqual(set(self.backend.documents[ident]['_source']),
                             {'namespace', 'workspace', 'state', 'revision', 'updated_at'})

    def test_correction_replay_and_history_survive_reopen(self):
        with patch('sqlite3.connect', side_effect=AssertionError('must not open SQLite')):
            _exercise_correction(self, self.service, lambda: OpenSearchService(self.make_authority()))

    def test_exact_revision_is_disabled_by_default(self):
        args = {'id': 'fixture', 'revision': 1}
        with (patch.object(self.backend, '_request', side_effect=AssertionError('must not read')),
              patch('sqlite3.connect', side_effect=AssertionError('must not open SQLite'))):
            for op in ('select_retained_revision', 'memory_select_retained_revision'):
                with self.subTest(operation=op), self.assertRaises(UnknownOperation):
                    self.service.dispatch(op, args, _READ)

    def test_exact_revision_metadata_is_independent_of_temporal_recall(self):
        ident = self.service.dispatch('remember', _CREATE, _WRITE)['id']
        boundary = '2024-02-01T00:00:00Z'
        for revision in (1, 2):
            self.service.dispatch('correct', {'id': ident, 'expected_revision': revision,
                                              'content': f'Copper Orchid correction {revision}',
                                              'source': f'fixture:{revision}', 't_valid': boundary}, _WRITE)
        service = OpenSearchService(self.make_authority(), enable_exact_revision_metadata=True)
        with patch('sqlite3.connect', side_effect=AssertionError('must not open SQLite')):
            result = service.dispatch('memory_select_retained_revision', {'id': ident, 'revision': 2}, _READ)
            self.assertEqual(set(result), {'id', 'revision', 'status', 'category', 'source',
                                           'updated_at', 't_valid', 't_invalid', 'content_sha256'})
            self.assertEqual((result['id'], result['revision'], result['status'], result['source']),
                             (ident, 2, 'superseded', 'fixture:1'))
            self.assertEqual(result['t_valid'], result['t_invalid'])
            with self.assertRaises(ContractError):
                service.dispatch('select_retained_revision', {'id': ident, 'revision': 4}, _READ)
        for instant, revision in (('2024-01-15T00:00:00Z', 1), (boundary, 3)):
            recalled = service.dispatch('search_hybrid', {'query': 'Copper Orchid', 'as_of': instant}, _READ)
            self.assertEqual([row['revision'] for row in recalled['results']], [revision])
        with self.assertRaises(UnsupportedArgument):
            service.dispatch('inspect', {'id': ident, 'revision': 2}, _READ)

    def test_exact_revision_requires_trusted_scope_and_explicit_arguments(self):
        args = {'id': 'fixture', 'revision': 1}
        op = 'select_retained_revision'
        self.service = OpenSearchService(self.authority, enable_exact_revision_metadata=True)
        with patch.object(self.authority, '_read', side_effect=AssertionError('must not read')):
            with self.assertRaises(ContractPermissionError):
                self.service.dispatch(op, args)
            for principal in (AuthorityPrincipal(_NAMESPACE, 'other', 'read'),
                              AuthorityPrincipal('other', _WORKSPACE, 'write'),
                              AuthorityPrincipal(_NAMESPACE, _WORKSPACE, 'admin')):
                with self.subTest(principal=principal), self.assertRaises(AuthorizationError):
                    self.service.dispatch(op, args, principal)
            for field in ('workspace', 'namespace', 'actor', 'as_of'):
                with self.subTest(field=field), self.assertRaises(UnsupportedArgument):
                    self.service.dispatch(op, {**args, field: 'fixture'}, _READ)
            with self.assertRaises(MissingArgument):
                self.service.dispatch(op, {'id': args['id']}, _READ)
            for revision in (True, 0, -1, '1'):
                with self.subTest(revision=revision), self.assertRaises(ContractError):
                    self.service.dispatch(op, {**args, 'revision': revision}, _READ)

    def test_correction_history_does_not_require_mcp_adapter(self):
        record = self.service.dispatch('remember', _CREATE, _WRITE)
        with patch.dict('sys.modules', {'adapters.opensearch_revision_mcp': None}):
            result = self.service.dispatch('correction_history', {'id': record['id']}, _READ)
        self.assertEqual(result['events'], [])

    def test_retention_preview_execute_and_receipt_survive_reopen(self):
        self.backend = ReceiptFixture()
        self.authority = self.make_authority()
        self.authority.initialize()
        with patch('sqlite3.connect', side_effect=AssertionError('must not open SQLite')):
            def reopen():
                return OpenSearchService(self.make_authority())

            _exercise_retention(self, reopen(), reopen)

    def test_explicit_hold_is_rejected_before_deadline_write(self):
        ident = self.service.dispatch('remember', _CREATE, _WRITE)['id']
        args = {'id': ident, 'expires_at': '2000-01-01T00:00:00Z', 'expected_revision': 1}
        with patch.object(self.authority, 'set_retention', side_effect=AssertionError('must not write')):
            for op in ('set_retention', 'memory_set_retention'):
                with self.subTest(operation=op), self.assertRaises(UnsupportedArgument):
                    self.service.dispatch(op, {**args, 'policy': 'hold'}, _WRITE)
        preview = self.service.dispatch('retention_preview', {'now': '2027-01-01T00:00:00Z'}, _READ)
        self.assertEqual(preview['items'], [])
        self.assertEqual(self.service.dispatch('inspect', {'id': ident}, _READ)['revision'], 1)

    def test_literal_bsc_is_explicit_and_uses_the_transport_result_shape(self):
        with patch('sqlite3.connect', side_effect=AssertionError('must not open SQLite')):
            repo = OpenSearchAggregate(SearchFixture(), _NAMESPACE, _WORKSPACE)
            repo.initialize()
            bsc = OpenSearchLiteralBSC(repo, self.authority)
            with self.assertRaises(ValueError):
                OpenSearchService(self.make_authority(), literal_bsc=bsc)
            service = OpenSearchService(self.authority, literal_bsc=bsc)
            ident = service.dispatch('remember', _CREATE, _WRITE)['id']
            put = {'subject': 'Orchid', 'relation': 'owner', 'value': 'Mira', 'dimensions': 256,
                   'memory_id': ident, 'request_id': 'fixture-bsc'}
            query = {'subject': 'Orchid', 'relation': 'owner', 'candidates': ['Mira'], 'dimensions': 256}
            with (patch.object(self.backend, '_request') as source, patch.object(repo.backend, '_request') as aggregate):
                with self.assertRaises(AuthorizationError):
                    service.dispatch('memory_bsc_put_association', put, _READ)
                with self.assertRaises(ContractError):
                    service.dispatch('memory_bsc_query_association', {**query, 'candidates': [True]}, _READ)
                with self.assertRaises(UnknownOperation):
                    self.service.dispatch('memory_bsc_query_association', query, _READ)
                repo.scope['workspace'] = 'other'
                try:
                    with self.assertRaises(AuthorizationError):
                        service.dispatch('memory_bsc_query_association', query, _READ)
                finally:
                    repo.scope['workspace'] = _WORKSPACE
                source.assert_not_called()
                aggregate.assert_not_called()
            first = service.dispatch('memory_bsc_put_association', put, _WRITE)
            self.assertEqual(service.dispatch('memory_bsc_put_association', put, _WRITE), first)
            self.assertEqual(service.dispatch('memory_bsc_query_association', query, _READ),
                             {'result': [['Mira', 1.0]]})
            seq = service.dispatch('bsc_put_sequence', {'items': ['one', 'two'], 'dimensions': 256}, _WRITE)
            result = service.dispatch('bsc_query_sequence', {'sequence': ['one', 'two'], 'dimensions': 256}, _READ)
            self.assertEqual(result['result'][0]['id'], seq['id'])
            service.dispatch('forget', {'id': ident, 'expected_revision': 1}, _WRITE)
            self.assertEqual(service.dispatch('memory_bsc_query_association', query, _READ), {'result': []})

    def test_refusals_never_reach_backend_or_embedder(self):
        dispatch = self.service.dispatch
        cases = [
            (ContractPermissionError, 'health', {}, None),
            (ContractPermissionError, 'health', {}, {'role': 'write'}),
            (AuthorizationError, 'health', {}, AuthorityPrincipal('other', _WORKSPACE, 'read')),
            (AuthorizationError, 'usage', {}, AuthorityPrincipal(_NAMESPACE, 'global', 'read')),
            (AuthorizationError, 'inspect', {'id': 'a' * 32}, AuthorityPrincipal(_NAMESPACE, _WORKSPACE, 'admin')),
            (AuthorizationError, 'remember', _CREATE, _READ),
            (AuthorizationError, 'set_retention', {}, _READ),
            (AuthorizationError, 'retention_execute', {}, _READ),
            (AuthorizationError, 'correct', {'id': 'a' * 32, 'source': 'fixture', 'content': 'fixture',
                                             'expected_revision': 1}, AuthorityPrincipal(_NAMESPACE, _WORKSPACE, 'write')),
            (UnsupportedArgument, 'correct', {'actor': 'request-supplied'}, _WRITE),
            (UnsupportedArgument, 'correction_history', {'id': 'a' * 32, 'workspace': 'other'}, _READ),
            (ContractError, 'correction_history', {'id': 'a' * 32, 'limit': True}, _READ),
            (ContractError, 'retention_execute', {'now': '2024-03-02T00:00:00Z',
                                                'policy_version': 'opensearch-retention-v1', 'preview_hash': 'a' * 64,
                                                'confirmed': False, 'request_id': 'retention-denied'}, _WRITE),
            (UnknownOperation, 'backup', {}, _WRITE),
            (UnknownOperation, 'memory_list_facts', {}, _READ),
            (UnknownOperation, [], {}, _READ),
            (UnsupportedArgument, 'health', {'workspace': _WORKSPACE}, _READ),
            (UnsupportedArgument, 'usage', {'namespace': _NAMESPACE}, _READ),
            (UnsupportedArgument, 'remember', {**_CREATE, 'visibility': 'private'}, _WRITE),
            (UnsupportedArgument, 'search_hybrid', {'query': 'fixture', 'resolve': None}, _READ),
            (MissingArgument, 'forget', {'id': 'a' * 32}, _WRITE),
            (MissingArgument, 'correct', {'id': 'a' * 32, 'source': 'fixture', 'content': 'fixture'}, _WRITE),
            (ContractError, 'forget', {'id': 'a' * 32, 'expected_revision': True}, _WRITE),
            (ContractError, 'browse', {'offset': '0'}, _READ),
            (ContractError, 'search_hybrid', {'query': 'fixture', 'prefetch': 'false'}, _READ),
            (ContractError, 'search_hybrid', {'query': 'fixture', 'limit': 21, 'prefetch': True}, _READ),
            (ContractError, 'health', [], _READ),
        ]
        with (patch.object(self.backend, '_request') as request, patch.object(self.embedder, 'embed') as embed):
            for error, operation, args, principal in cases:
                with self.subTest(operation=operation, args=args, error=error):
                    with self.assertRaises(error):
                        dispatch(operation, args, principal=principal)
            request.assert_not_called()
            embed.assert_not_called()

    def test_prefetch_caps_the_native_search_limit(self):
        with patch.object(self.authority, 'search', wraps=self.authority.search) as search:
            self.service.dispatch('search_hybrid', {'query': 'fixture', 'limit': 20, 'prefetch': True}, _READ)
            self.assertEqual(search.call_args.args, ('fixture', 8))
            self.assertIs(search.call_args.kwargs['prefetch'], True)

    def test_backend_failure_is_not_abstention_and_usage_is_local(self):
        with (patch('sqlite3.connect', side_effect=AssertionError('must not open SQLite')),
              patch.object(self.backend, '_request', side_effect=RuntimeError('private diagnostic')) as request):
            with self.assertRaises(AuthorityUnavailable) as failure:
                self.service.dispatch('search_hybrid', {'query': 'fixture'}, _READ)
            self.assertNotIn('private diagnostic', str(failure.exception))
            request.reset_mock()
            usage = self.service.dispatch('usage', {}, _READ)
            self.assertEqual(usage['windows']['since_start']['search']['errors'], 1)
            request.assert_not_called()

    def test_scope_drift_and_index_replacement_refuse(self):
        with patch.dict(self.authority.scope, workspace='another'):
            with self.assertRaises(AuthorizationError):
                self.service.dispatch('usage', {}, _READ)
        self.backend.index_uuid = 'replacement'
        with self.assertRaises(AuthorityUnavailable):
            self.service.dispatch('health', {}, _READ)

    def test_wrong_scope_document_is_never_returned_or_mutated(self):
        ident = self.service.dispatch('remember', _CREATE, _WRITE)['id']
        doc = self.backend.documents[ident]
        doc['_source']['workspace'] = 'other-workspace'
        with self.assertRaises(AuthorityUnavailable):
            self.service.dispatch('inspect', {'id': ident}, _READ)
        with self.assertRaises(AuthorityUnavailable):
            self.service.dispatch('forget', {'id': ident, 'expected_revision': 1}, _WRITE)
        self.assertEqual(doc['_source']['state'], 'active')
        self.assertEqual(self.service.dispatch('browse', {}, _READ)['results'], [])
        self.assertEqual(self.service.dispatch('search_hybrid', {'query': 'Copper Orchid'}, _READ)['results'], [])

    def test_startup_verifies_but_does_not_initialize(self):
        self.backend.mapping = None
        authority = self.make_authority()
        with patch.object(self.backend, '_request', wraps=self.backend._request) as request:
            with self.assertRaises(AuthorityUnavailable):
                OpenSearchService(authority)
            self.assertTrue(request.call_args_list)
            self.assertTrue(all(call.args[0] == 'GET' for call in request.call_args_list))

    def test_sqlite_contract_has_shared_fields_but_different_revision_and_inventory_semantics(self):
        from palimpsest.service import Service

        with TemporaryDirectory(dir=Path(__file__).resolve().parent.parent) as directory:
            sqlite = Service.open_database(Path(directory) / 'fixture.sqlite3', _NAMESPACE, _WORKSPACE)
            native = self.service
            local = sqlite.dispatch('remember', _CREATE)
            remote = native.dispatch('remember', _CREATE, _WRITE)
            common = {'content', 'source', 'category', 'namespace', 'workspace', 'status'}
            self.assertEqual({key: local[key] for key in common}, {key: remote[key] for key in common})
            # SQLite requires verified provenance for recall and correction; the
            # native label does not carry SQLite's evidence semantics.
            query = {'query': 'Copper Orchid'}
            self.assertEqual(sqlite.dispatch('search_hybrid', query)['retrieval_status'], 'insufficient_evidence')
            repair = sqlite.dispatch('provenance_repair', {'id': local['id'], 'user_confirmed': True})
            self.assertTrue(repair['repair_applied'])
            local_search = sqlite.dispatch('search_hybrid', query)
            remote_search = native.dispatch('search_hybrid', query, _READ)
            self.assertEqual(local_search['retrieval_status'], 'supported')
            self.assertEqual(remote_search['retrieval_status'], 'supported')
            envelope = {'results', 'retrieval_status', 'abstention_reason', 'retrieval_metadata_version', 'as_of'}
            self.assertTrue(envelope <= local_search.keys())
            self.assertEqual(remote_search.keys(), envelope)
            self.assertEqual(local_search['retrieval_metadata_version'], 'retrieval-v2')
            self.assertNotEqual(remote_search['retrieval_metadata_version'], local_search['retrieval_metadata_version'])
            local_inventory = sqlite.dispatch('list_facts', {})
            self.assertEqual(local_inventory.keys(), {'results'})
            self.assertEqual([row['id'] for row in local_inventory['results']], [local['id']])
            self.assertEqual(native.dispatch('browse', {}, _READ).keys(), {'results', 'next_offset'})
            with self.assertRaises(UnknownOperation):
                sqlite.dispatch('browse', {})
            with self.assertRaises(UnknownOperation):
                sqlite.dispatch('usage', {})
            self.assertEqual(sqlite.dispatch('health', {})['engine'], native.dispatch('health', {}, _READ)['engine'])
            change = {'content': 'Copper Orchid updated fixture.', 'source': 'correction',
                      't_valid': '2024-02-01T00:00:00Z'}
            local_next = sqlite.dispatch('correct', {**change, 'id': local['id'], 'request_id': 'update'})
            remote_next = native.dispatch('correct', {**change, 'id': remote['id'], 'expected_revision': 1}, _WRITE)
            self.assertNotEqual(local_next['id'], local['id'])
            self.assertEqual(remote_next['id'], remote['id'])
            self.assertIn('correction_event_id', local_next)
            self.assertEqual(remote_next['revision'], 2)
            local_history = sqlite.dispatch('inspect', {'id': local_next['id']})['history']
            self.assertEqual([row['id'] for row in local_history], [local['id'], local_next['id']])
            self.assertEqual(local_history[0]['content'], _CREATE['content'])
            with self.assertRaises(UnknownOperation):
                sqlite.dispatch('select_retained_revision', {'id': local['id'], 'revision': 1})
            self.assertEqual(len(native.dispatch('inspect', {'id': remote['id']}, _READ)['history']), 1)
            self.assertIn('affected_ids', sqlite.dispatch('forget', {'id': local_next['id']}))
            self.assertEqual(native.dispatch('forget', {'id': remote['id'], 'expected_revision': 2}, _WRITE),
                             {'id': remote['id'], 'status': 'deleted', 'revision': 3})


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_NATIVE_SERVICE_LIVE') == '1',
                     'requires opt-in to the exact disposable loopback node on port 19273')
class LiveOpenSearchServiceTests(unittest.TestCase):
    def test_core_lifecycle_and_payload_free_readback(self):
        index = 'palimpsest-service-contract-' + uuid4().hex
        def disposable_backend(index):
            backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', index, 2)
            root = backend._request('GET', '/', root=True)
            self.assertEqual(root.get('cluster_name'), 'palimpsest-authority-contract-test')
            self.assertEqual(root.get('version', {}).get('distribution'), 'opensearch')
            template = '/_index_template/' + index

            def cleanup(path, *, root=False):
                backend._request('DELETE', path, root=root, allow_not_found=True)
                self.assertEqual(backend._request('GET', path, root=root, allow_not_found=True)['status'], 404)

            self.addCleanup(cleanup, template, root=True)
            self.assertIs(backend._request('PUT', template, {
                'index_patterns': [index], 'template': {'settings': {'number_of_replicas': 0}},
            }, root=True)['acknowledged'], True)
            self.addCleanup(cleanup, '')
            return backend

        backend = disposable_backend(index)

        def authority():
            return OpenSearchAuthority(backend, Embeddings(), _NAMESPACE, _WORKSPACE)

        def reopen():
            return OpenSearchService(authority(), enable_exact_revision_metadata=True)

        with patch('sqlite3.connect', side_effect=AssertionError('must not open SQLite')):
            authority().initialize()
            service = reopen()
            ident = _exercise_lifecycle(self, service, reopen)
            _exercise_correction(self, service, reopen)
            _exercise_retention(self, service, reopen)
            persisted = backend._request('GET', '/_doc/' + ident)['_source']
            self.assertEqual(set(persisted), {'namespace', 'workspace', 'state', 'revision', 'updated_at'})
            self.assertEqual((persisted['state'], persisted['revision']), ('forgotten', 3))
            boundary = '2024-03-01T00:00:00Z'
            text = 'Copper Orchid exact audit fixture.'
            audit_id = service.dispatch('remember', {**_CREATE, 'content': text, 't_valid': boundary,
                                                      'request_id': 'exact-audit-live'}, _WRITE)['id']
            service.dispatch('correct', {'id': audit_id, 'expected_revision': 1, 'content': text,
                                         'source': 'exact-audit-successor', 't_valid': boundary}, _WRITE)
            params = {'id': audit_id, 'revision': 1}
            metadata = reopen().dispatch('select_retained_revision', params, _READ)
            self.assertEqual((metadata['id'], metadata['revision'], metadata['status']),
                             (audit_id, 1, 'superseded'))
            self.assertEqual((metadata['t_valid'], metadata['t_invalid']), (boundary, boundary))
            self.assertNotIn('content', metadata)
            with self.assertRaises(AuthorizationError):
                reopen().dispatch('select_retained_revision', params,
                                  AuthorityPrincipal(_NAMESPACE, 'other', 'read'))
            service.dispatch('forget', {'id': audit_id, 'expected_revision': 2}, _WRITE)
            with self.assertRaises(ContractError):
                reopen().dispatch('select_retained_revision', params, _READ)
            source = authority()
            repo = OpenSearchAggregate(disposable_backend(index + '-literal'), _NAMESPACE, _WORKSPACE)
            repo.initialize()
            literal = OpenSearchService(source, literal_bsc=OpenSearchLiteralBSC(repo, source))
            record = literal.dispatch('remember', {**_CREATE, 'request_id': 'bsc-source'}, _WRITE)['id']
            put = {'subject': 'Orchid', 'relation': 'owner', 'value': 'Mira', 'memory_id': record,
                   'dimensions': 256, 'request_id': 'live-bsc'}
            query = {'subject': 'Orchid', 'relation': 'owner', 'candidates': ['Mira'], 'dimensions': 256}
            first = literal.dispatch('bsc_put_association', put, _WRITE)
            self.assertEqual(literal.dispatch('bsc_put_association', put, _WRITE), first)
            self.assertEqual(literal.dispatch('bsc_query_association', query, _READ), {'result': [['Mira', 1.0]]})
            literal.dispatch('forget', {'id': record, 'expected_revision': 1}, _WRITE)
            self.assertEqual(literal.dispatch('bsc_query_association', query, _READ), {'result': []})
