import copy
import os
import unittest
import uuid
from typing import Any
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import (
    _RETENTION_BATCH_MAX,
    OpenSearchAuthority,
    WriteConflict,
    _digest,
)
from palimpsest.opensearch_retention_receipt import retention_receipt
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

_REQUEST_ID = ' Synthetic receipt / \u03b1 '
_EXPIRY = '2026-01-01T00:00:00Z'
_CUTOFF = '2026-01-02T00:00:00Z'
_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')


class ReceiptFixture(OpenSearchFixture):
    def _request(self, method, path, body=None, **kwargs) -> Any:
        if path.startswith('/_search?') and body is not None and body.get('track_total_hits') is False:
            assert method == 'POST' and 'allow_partial_search_results=false' in path
            assert body['_source'] is False and body['seq_no_primary_term'] is True
            assert body['size'] == _RETENTION_BATCH_MAX + 1
            filters = {key: value for clause in body['query']['bool']['filter']
                       for key, value in clause['term'].items()}
            assert set(filters) == {'namespace', 'workspace', 'state', 'retention_request_id'}
            hits = [{k: doc[k] for k in ('_index', '_id', '_seq_no', '_primary_term')}
                    for doc in self.documents.values()
                    if all(doc['_source'].get(k) == v for k, v in filters.items())]
            return {'timed_out': False, '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                    'hits': {'hits': hits[:body['size']]}}
        result: Any = super()._request(method, path, body, **kwargs)
        if path.startswith('/_mget?realtime=true&_source_includes='):
            assert body is not None
            includes = set(path.split('=', 2)[-1].split(','))
            assert includes == {'namespace', 'workspace', 'state', 'revision', 'expires_at',
                                'retention_request_id', 'retention_receipt'}
            assert 1 <= len(body['ids']) <= _RETENTION_BATCH_MAX
            for doc in result['docs']:
                if '_source' in doc:
                    doc['_source'] = {k: v for k, v in doc['_source'].items() if k in includes}
        return result


class RetentionReceiptTests(unittest.TestCase):
    def setUp(self):
        self.backend = ReceiptFixture()
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'synthetic', 'receipts')
        self.authority.initialize()

    def prepare(self, count):
        ids = []
        for n in range(count):
            row = self.authority.remember(f'Synthetic Orchid payload {n}', 'synthetic source',
                                          request_id=f'create-{n}')
            ids.append(row['id'])
            self.authority.set_retention(row['id'], _EXPIRY, expected_revision=1)
        preview = self.authority.retention_preview(_CUTOFF)
        return ids, (preview['now'], preview['policy_version'], preview['preview_hash'], True, _REQUEST_ID)

    def test_applied_is_read_only_and_returns_only_allowlisted_metadata(self):
        ids, args = self.prepare(2)
        self.authority.retention_execute(*args)
        # Even if a malformed backend includes extra nested keys, don't echo them.
        self.backend.documents[ids[0]]['_source']['retention_receipt']['content'] = 'synthetic nested canary'
        self.backend.documents[ids[0]]['_source']['content'] = 'synthetic top-level canary'
        reopened = OpenSearchAuthority(self.backend, self.authority.embedder, 'synthetic', 'receipts')
        with (patch.object(self.backend, '_request', wraps=self.backend._request) as request,
              patch.object(self.authority.embedder, 'embed', side_effect=AssertionError('no embeddings'))):
            result = retention_receipt(reopened, _REQUEST_ID)
        self.assertEqual(result, {
            'contract_version': 'opensearch-retention-v1', 'scope': {'namespace': 'synthetic', 'workspace': 'receipts'},
            'request_id': _REQUEST_ID, 'status': 'applied', 'counts': {'tombstoned': 2, 'expected': 2},
            'receipt_digest': _digest(args[0], args[1], args[2]),
            'receipts': [{'id': ident, 'revision': 3, 'expires_at': _EXPIRY} for ident in sorted(ids)],
        })
        calls = request.call_args_list
        self.assertEqual([c.args[0] for c in calls], ['GET', 'GET', 'POST', 'POST', 'GET', 'GET'])
        self.assertTrue(calls[3].args[1].startswith('/_mget?realtime=true&_source_includes='))
        self.assertNotIn(_REQUEST_ID, repr(calls[2:4]))

    def test_pre_cutover_preview_fails_closed_on_simulated_backend_denial(self):
        # Offline client regression only: this fixture cannot enforce backend privileges.
        (ident,), args = self.prepare(1)
        before = copy.deepcopy(self.backend.documents)
        previous = before[ident]
        request = self.backend._request
        attempted = []

        def deny_writes(method, path, body=None, **kwargs):
            if method == 'PUT':
                attempted.append((path, body))
                raise RuntimeError('OpenSearch vector request failed')
            return request(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=deny_writes):
            with self.assertRaisesRegex(RuntimeError, 'OpenSearch vector request failed'):
                self.authority.retention_execute(*args)

        [(path, tombstone)] = attempted
        target, _, query = path.partition('?')
        self.assertEqual(target, f'/_doc/{ident}')
        self.assertIn(f'if_seq_no={previous["_seq_no"]}', query.split('&'))
        self.assertIn(f'if_primary_term={previous["_primary_term"]}', query.split('&'))
        self.assertEqual(tombstone['state'], 'expired')
        self.assertEqual(self.backend.documents, before)
        self.assertEqual(retention_receipt(self.authority, _REQUEST_ID)['status'], 'not_found')

    def test_interrupted_execute_reports_only_the_persisted_tombstone(self):
        ids, args = self.prepare(2)
        write = self.authority._write

        def fail_after_first(ident, row, previous):
            if ident == ids[0]:  # The fixture previews newest first.
                raise WriteConflict('synthetic CAS conflict')
            return write(ident, row, previous)

        with patch.object(self.authority, '_write', side_effect=fail_after_first):
            with self.assertRaisesRegex(ValueError, 'preview changed'):
                self.authority.retention_execute(*args)
        result = retention_receipt(self.authority, _REQUEST_ID)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['counts'], {'tombstoned': 1, 'expected': 2})
        self.assertEqual([receipt['id'] for receipt in result['receipts']], [ids[1]])
        self.assertEqual(self.backend.documents[ids[0]]['_source']['state'], 'active')

    def test_empty_execute_has_no_receipt_and_request_id_is_exact(self):
        _, args = self.prepare(0)
        self.assertEqual(self.authority.retention_execute(*args)['counts']['tombstoned'], 0)
        with patch.object(self.backend, '_request', wraps=self.backend._request) as request:
            result = retention_receipt(self.authority, _REQUEST_ID)
        self.assertEqual(result['status'], 'not_found')
        self.assertEqual(result['counts'], {'tombstoned': 0, 'expected': None})
        self.assertIsNone(result['receipt_digest'])
        self.assertEqual(result['receipts'], [])
        self.assertFalse(any(c.args[1].startswith('/_mget') for c in request.call_args_list))
        _, args = self.prepare(1)
        self.authority.retention_execute(*args)
        self.assertEqual(retention_receipt(self.authority, _REQUEST_ID.strip())['status'], 'not_found')

    def test_other_workspace_namespace_state_and_request_are_not_visible(self):
        ids, args = self.prepare(1)
        self.authority.retention_execute(*args)
        doc = self.backend.documents.pop(ids[0])
        for n, overrides in enumerate(({'workspace': 'other'}, {'namespace': 'other'}, {'state': 'active'},
                                       {'retention_request_id': 'e' * 64})):
            other = copy.deepcopy(doc)
            other['_id'] = f'{n:032x}'
            other['_source'].update(overrides)
            self.backend.documents[other['_id']] = other
        self.assertEqual(retention_receipt(self.authority, _REQUEST_ID)['status'], 'not_found')

    def test_input_validation_precedes_backend_work(self):
        with patch.object(self.backend, '_request') as request:
            for value in (None, 12, '', '  ', 'bad\x00id', 'r' * 257):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'invalid request id'):
                    retention_receipt(self.authority, value)
        request.assert_not_called()

    def test_inconsistent_or_malformed_receipts_are_unconfirmed(self):
        ids, args = self.prepare(2)
        self.authority.retention_execute(*args)
        row = self.backend.documents[ids[0]]['_source']
        for key, value in (('count', 1), ('count', True), ('count', _RETENTION_BATCH_MAX + 1),
                           ('digest', 'e' * 64), ('digest', 'e' * 32)):
            original = row['retention_receipt'][key]
            row['retention_receipt'][key] = value
            with self.subTest(key=key, value=value), self.assertRaisesRegex(RuntimeError, 'retention receipt'):
                retention_receipt(self.authority, _REQUEST_ID)
            row['retention_receipt'][key] = original
        for ident in ids:
            self.backend.documents[ident]['_source']['retention_receipt']['count'] = 1
        with self.assertRaisesRegex(RuntimeError, 'retention receipt'):
            retention_receipt(self.authority, _REQUEST_ID)

    def test_realtime_mismatch_is_not_reported_as_missing_or_partial(self):
        ids, args = self.prepare(1)
        self.authority.retention_execute(*args)
        request = self.backend._request

        for mutation in ({'found': False}, {'_index': 'other'}, {'_seq_no': 999}, {'error': 'synthetic'},
                         {'_source': {**self.backend.documents[ids[0]]['_source'], 'workspace': 'other'}},
                         {'_source': {**self.backend.documents[ids[0]]['_source'], 'retention_request_id': 'e' * 64}}):
            def changed(method, path, body=None, *, mutation=mutation, **kwargs):
                reply = request(method, path, body, **kwargs)
                if path.startswith('/_mget'):
                    reply['docs'][0].update(mutation)
                return reply

            with (self.subTest(mutation=mutation), patch.object(self.backend, '_request', side_effect=changed),
                  self.assertRaisesRegex(RuntimeError, 'retention receipt')):
                retention_receipt(self.authority, _REQUEST_ID)

    def test_excess_matches_fail_before_any_readback(self):
        ids, args = self.prepare(1)
        self.authority.retention_execute(*args)
        template = self.backend.documents.pop(ids[0])
        for n in range(_RETENTION_BATCH_MAX + 1):
            ident = f'{n:032x}'
            doc = copy.deepcopy(template)
            doc['_id'] = ident
            doc['_source']['retention_receipt']['count'] = _RETENTION_BATCH_MAX
            self.backend.documents[ident] = doc
        with patch.object(self.backend, '_request', wraps=self.backend._request) as request:
            with self.assertRaisesRegex(RuntimeError, 'bounded batch'):
                retention_receipt(self.authority, _REQUEST_ID)
            self.assertFalse(any(c.args[1].startswith('/_mget') for c in request.call_args_list))
        del self.backend.documents[f'{_RETENTION_BATCH_MAX:032x}']
        self.assertEqual(retention_receipt(self.authority, _REQUEST_ID)['counts'],
                         {'tombstoned': _RETENTION_BATCH_MAX, 'expected': _RETENTION_BATCH_MAX})

    def test_inconsistent_shard_counts_cannot_report_a_partial_receipt(self):
        _, args = self.prepare(2)
        self.authority.retention_execute(*args)
        request = self.backend._request
        complete = {'total': 2, 'successful': 2, 'failed': 0}
        for mutation in ({'_shards': {**complete, 'successful': 1}},
                         {'_shards': {**complete, 'total': True}},
                         {'_shards': {'failed': 0}}, {'error': 'synthetic-incomplete'}):
            def incomplete(method, path, body=None, *, mutation=mutation, **kwargs):
                result = request(method, path, body, **kwargs)
                if path.startswith('/_search'):
                    result.update(mutation)
                    result['hits']['hits'] = result['hits']['hits'][:1]
                return result

            with self.subTest(mutation=mutation), patch.object(self.backend, '_request', side_effect=incomplete) as call:
                with self.assertRaisesRegex(RuntimeError, 'retention receipt search was incomplete'):
                    retention_receipt(self.authority, _REQUEST_ID)
                self.assertFalse(any(args.args[1].startswith('/_mget') for args in call.call_args_list))

    def test_incomplete_search_and_index_replacement_fail_closed(self):
        ids, args = self.prepare(1)
        self.authority.retention_execute(*args)
        request = self.backend._request
        for mutation in ({'timed_out': True}, {'_shards': {'failed': 1}}, {'hits': None},
                         {'hits': {'hits': [{}]}}, {'hits': {'hits': [self.backend.documents[ids[0]]] * 2}}):
            def incomplete(method, path, body=None, *, mutation=mutation, **kwargs):
                result = request(method, path, body, **kwargs)
                if path.startswith('/_search'):
                    result.update(mutation)
                return result

            with (self.subTest(mutation=mutation), patch.object(self.backend, '_request', side_effect=incomplete),
                  self.assertRaisesRegex(RuntimeError, 'retention receipt')):
                retention_receipt(self.authority, _REQUEST_ID)

        def replaced(method, path, body=None, **kwargs):
            if path.startswith('/_mget'):
                self.backend.index_uuid = 'replacement'
            return request(method, path, body, **kwargs)

        with (patch.object(self.backend, '_request', side_effect=replaced),
              self.assertRaisesRegex(RuntimeError, 'index or cluster changed')):
            retention_receipt(self.authority, _REQUEST_ID)


class DisposableRetentionOpenSearch(unittest.TestCase):
    def open_retention_authority(self):
        if not _PORT and os.environ.get('PALIMPSEST_REQUIRE_LIVE_OPENSEARCH') != '1':
            self.skipTest('requires an explicit disposable loopback OpenSearch port')
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
        index = 'palimpsest-receipt-contract-' + uuid.uuid4().hex
        backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(_PORT)}', index, 2, auth_mode='none')
        root = backend._request('GET', '/', root=True)
        self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        self.assertEqual(root['version']['distribution'], 'opensearch')
        store = OpenSearchAuthority(backend, Embeddings(), 'receipt-contract-test', 'synthetic-fixtures')

        def delete_index():
            backend._request('DELETE', '', allow_not_found=True)
            reply = backend._request('GET', '', allow_not_found=True)
            self.assertEqual(reply['status'], 404)
            self.assertEqual(reply['error']['index'], index)

        self.addCleanup(delete_index)
        self.assertIs(backend._request('PUT', '', {
            'settings': {'index': {'knn': True, 'knn.derived_source.enabled': False, 'number_of_replicas': 0}},
            'mappings': store._mapping(),
        })['acknowledged'], True)
        store.verify()
        return store


class LiveRetentionReceiptTests(DisposableRetentionOpenSearch):
    def test_live_retention_retry_rejects_stale_receipt_versions(self):
        store = self.open_retention_authority()
        backend = store.backend
        row = store.remember('Synthetic retention replay revision fixture', 'synthetic')
        scheduled = store.set_retention(row['id'], _EXPIRY, expected_revision=1)
        self.assertEqual(scheduled['revision'], 2)
        preview = store.retention_preview(_CUTOFF)
        args = (preview['now'], preview['policy_version'], preview['preview_hash'], True, _REQUEST_ID)
        applied = store.retention_execute(*args)
        self.assertEqual(applied['counts']['tombstoned'], 1)
        path = '/_doc/' + row['id']
        tombstone = backend._request('GET', path)
        native_request = backend._request
        writes = []

        def stale_search(method, path, body=None, **kwargs):
            if method in ('PUT', 'PATCH', 'DELETE'):
                writes.append(method)
                raise AssertionError('retention replay must never write')
            result = native_request(method, path, body, **kwargs)
            if path.startswith('/_search?'):
                hit, = result['hits']['hits']
                self.assertEqual(hit['_id'], row['id'])
                self.assertEqual(hit['_seq_no'], tombstone['_seq_no'])
                hit['_seq_no'] += 1
            return result

        with patch.object(backend, '_request', side_effect=stale_search):
            with self.assertRaisesRegex(RuntimeError, 'invalid OpenSearch retention receipt readback'):
                store.retention_execute(*args)
        self.assertEqual(writes, [])
        self.assertEqual(backend._request('GET', path), tombstone)
        self.assertEqual(store.retention_execute(*args), applied)

    def test_live_receipts_after_interrupted_execution_and_followup(self):
        self.assert_receipts_after_concurrent_deadline_change(self.open_retention_authority())

    def test_fixture_receipts_after_interrupted_execution_and_followup(self):
        store = OpenSearchAuthority(ReceiptFixture(), Embeddings(), 'synthetic', 'receipts')
        store.initialize()
        self.assert_receipts_after_concurrent_deadline_change(store)

    def assert_receipts_after_concurrent_deadline_change(self, store):
        backend = store.backend
        cutoff = '2099-01-02T00:00:00Z'
        midpoint = '2099-01-02T00:00:01Z'
        extended = '2099-01-02T00:00:02Z'
        self.assertLess(cutoff, midpoint)
        self.assertLess(midpoint, extended)
        ids = set()
        for n in range(2):
            ident = store.remember(f'Synthetic Orchid receipt payload {n}', 'synthetic source')['id']
            store.set_retention(ident, cutoff, expected_revision=1)
            ids.add(ident)

        def execute(authority, preview, request_id):
            return authority.retention_execute(preview['now'], preview['policy_version'],
                                               preview['preview_hash'], True, request_id)

        preview = store.retention_preview(cutoff)
        self.assertEqual({item['id'] for item in preview['items']}, ids)
        self.assertEqual(retention_receipt(store, _REQUEST_ID)['status'], 'not_found')
        reopened = OpenSearchAuthority(backend, Embeddings(), store.namespace, store.workspace)
        actual_write = store._write
        committed = []
        changed = {}

        def interrupted(ident, row, previous):
            if committed:
                # Change the document after selection, then send the stale CAS.
                reopened.set_retention(ident, extended, expected_revision=2)
                changed[ident] = backend._request('GET', '/_doc/' + ident)
            actual_write(ident, row, previous)
            committed.append(ident)

        with (patch.object(store, '_write', side_effect=interrupted),
              self.assertRaisesRegex(ValueError, 'preview changed')):
            execute(store, preview, _REQUEST_ID)
        (survivor,) = ids - set(committed)
        self.assertEqual(backend._request('GET', '/_doc/' + survivor), changed[survivor])
        self.assertEqual(changed[survivor]['_source']['expires_at'], extended)
        partial = retention_receipt(reopened, _REQUEST_ID)
        self.assertEqual(partial['status'], 'partial')
        self.assertEqual(partial['counts'], {'tombstoned': 1, 'expected': 2})
        self.assertEqual(partial['receipts'], [{'id': committed[0], 'revision': 3, 'expires_at': cutoff}])
        tombstone_path = '/_doc/' + committed[0]
        tombstone = copy.deepcopy(backend._request('GET', tombstone_path))
        self.assertEqual(tombstone['_id'], committed[0])
        self.assertEqual(tombstone['_index'], backend.index)
        self.assertIs(type(tombstone['_seq_no']), int)
        self.assertIs(type(tombstone['_primary_term']), int)
        digest = _digest(preview['now'], preview['policy_version'], preview['preview_hash'])
        self.assertEqual(tombstone['_source']['retention_receipt'], {'digest': digest, 'count': 2})
        self.assertEqual(partial['receipt_digest'], digest)
        with patch.object(backend, '_request', wraps=backend._request) as request:
            self.assertEqual(execute(reopened, preview, _REQUEST_ID), {
                'request_id': _REQUEST_ID, 'status': 'partial', 'counts': {'tombstoned': 1},
            })
        # Replay uses the same metadata-only read and identity recheck as an
        # explicit receipt lookup; neither path submits a write.
        self.assertEqual([call.args[:2] for call in request.call_args_list], [
            ('GET', ''),
            ('GET', '/'),
            ('POST', '/_search?allow_partial_search_results=false'),
            ('POST', '/_mget?realtime=true&_source_includes=namespace,workspace,state,revision,expires_at,retention_request_id,retention_receipt'),
            ('GET', ''),
            ('GET', '/'),
        ])
        self.assertEqual(backend._request('GET', tombstone_path), tombstone)
        self.assertEqual(reopened.retention_preview(cutoff)['items'], [])
        self.assertEqual(reopened.retention_preview(midpoint)['items'], [])
        followup = reopened.retention_preview(extended)
        self.assertEqual(followup['items'], [{'id': survivor, 'revision': 3, 'expires_at': extended}])
        self.assertEqual(execute(reopened, followup, 'synthetic-followup')['counts'], {'tombstoned': 1})
        applied = retention_receipt(reopened, 'synthetic-followup')
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual(applied['counts'], {'tombstoned': 1, 'expected': 1})
        self.assertEqual(applied['receipts'], [{'id': survivor, 'revision': 4, 'expires_at': extended}])
        self.assertEqual(retention_receipt(reopened, _REQUEST_ID), partial)
        self.assertEqual(backend._request('GET', tombstone_path), tombstone)
