"""Operation-bound forget receipts in the OpenSearch authority and MCP surface."""
import copy
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.authority_client import AuthorityClient
from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from palimpsest.security import AuthenticationError, Principal
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

_READ = 'fixture-read-' + 'r' * 32
_WRITE = 'fixture-write-' + 'w' * 32
_WRITE_B = 'fixture-write-b-' + 'b' * 32
_OLD_TOMBSTONE_KEYS = {'namespace', 'workspace', 'state', 'revision', 'updated_at'}
_RECEIPT_KEYS = {'contract_version', 'operation', 'scope', 'target', 'expected_revision',
                 'revision', 'actor', 'digest'}


class ForgetReceiptTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.provider = Embeddings()
        self.store = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        self.store.initialize()

    def remember(self, content='Copper Orchid synthetic canary payload.', request_id=None):
        return self.store.remember(content, 'synthetic-source', request_id=request_id)

    def test_old_no_id_forget_is_compatible_and_never_confirmable_by_id(self):
        record = self.remember()
        ident = record['id']
        self.assertEqual(self.store.forget(ident, 1),
                         {'id': ident, 'status': 'deleted', 'revision': 2})
        row = self.backend.documents[ident]['_source']
        self.assertEqual(set(row), _OLD_TOMBSTONE_KEYS)
        self.assertNotIn('Copper Orchid synthetic canary payload.', repr(row))
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.store.forget(ident, 1, request_id='new-id-after-old-tombstone', actor='a')
        self.assertEqual(self.backend.documents[ident]['_source'], row)
        with patch.object(self.backend, '_request') as requests:
            for revision in (0, -1, True, '1', None):
                with self.subTest(revision=revision), self.assertRaisesRegex(
                        ValueError, '^expected_revision must be a positive integer$'):
                    self.store.forget(ident, revision, request_id='invalid-revision', actor='a')
            requests.assert_not_called()

    def test_receipt_is_atomic_content_free_and_replays_once_after_restart(self):
        record = self.remember(request_id='create-receipt')
        ident = record['id']
        calls = []
        request = self.backend._request

        def counted(method, path, body=None, **kwargs):
            calls.append((method, path, body))
            return request(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=counted):
            result = self.store.forget(ident, 1, request_id='forget-receipt', actor='agent:a')
        puts = [entry for entry in calls if entry[0] == 'PUT']
        claim_puts = [entry for entry in puts if entry[1].startswith('/_create/')]
        tombstone_puts = [entry for entry in puts if entry[1].startswith('/_doc/' + ident)]
        claims = [doc for doc in self.backend.documents.values()
                  if doc['_source'].get('state') == 'forget_claim']
        self.assertEqual((len(claim_puts), len(tombstone_puts)), (1, 1))
        row = self.backend.documents[ident]['_source']
        self.assertEqual(set(row), _OLD_TOMBSTONE_KEYS | {'retention_request_id', 'retention_receipt'})
        self.assertEqual(row['state'], 'forgotten')
        self.assertEqual(row['revision'], 2)
        self.assertEqual(set(row['retention_receipt']), _RECEIPT_KEYS)
        self.assertEqual(row['retention_receipt']['contract_version'], 'opensearch-forget-v1')
        self.assertEqual(row['retention_receipt']['operation'], 'forget')
        self.assertEqual(row['retention_receipt']['scope'], {'namespace': 'vm', 'workspace': 'default'})
        self.assertEqual(row['retention_receipt']['target'], ident)
        self.assertEqual(row['retention_receipt']['expected_revision'], 1)
        self.assertEqual(row['retention_receipt']['revision'], 2)
        self.assertEqual(row['retention_receipt']['actor'], 'agent:a')
        self.assertRegex(row['retention_receipt']['digest'], r'^[a-f0-9]{64}$')
        self.assertEqual(puts[0][1].split('?', 1)[0],
                         '/_create/' + self.store._forget_claim_id(
                             self.store._forget_request_token('forget-receipt')))
        self.assertEqual(puts[0][2]['state'], 'forget_claim')
        self.assertEqual(tombstone_puts[0][2], row)
        self.assertEqual(result['id'], ident)
        self.assertEqual(result['status'], 'deleted')
        self.assertEqual(result['revision'], 2)
        self.assertEqual(result['request_id'], 'forget-receipt')
        self.assertEqual(result['receipt'], row['retention_receipt'])
        for forbidden in ('Copper Orchid synthetic canary payload.', 'content', 'vector', 'history'):
            self.assertNotIn(forbidden, json.dumps(row))
            self.assertNotIn(forbidden, json.dumps(result))
        snapshot = copy.deepcopy(self.backend.documents)
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]['_source']['retention_receipt'], row['retention_receipt'])
        with self.assertRaises(ValueError):
            self.store.inspect(ident)
        self.assertEqual(self.store.search('Copper Orchid'), [])
        self.assertEqual(self.store.browse()['results'], [])

        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        replay_calls = []
        request = self.backend._request

        def replay_counted(method, path, body=None, **kwargs):
            replay_calls.append((method, path))
            return request(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=replay_counted):
            replayed = reopened.forget(ident, 1, request_id='forget-receipt', actor='agent:a')
        self.assertEqual(replayed, result)
        self.assertFalse(any(method == 'PUT' for method, _ in replay_calls))
        self.assertEqual(self.backend.documents, snapshot)
        with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
            self.assertEqual(reopened.forget(ident, 1, request_id='forget-receipt', actor='agent:a'),
                             result)
            self.assertFalse(any(call.args[0] == 'PUT' for call in requests.call_args_list))

    def test_matching_replay_refuses_mismatches_without_leaking_state(self):
        first = self.remember('Copper Orchid first synthetic canary.', request_id='create-first')
        second = self.remember('Silver Orchid second synthetic canary.', request_id='create-second')
        old = self.remember('Petal old no-id synthetic canary.', request_id='create-old')
        ident, other = first['id'], second['id']
        committed = self.store.forget(ident, 1, request_id='forget-first', actor='agent:a')
        old_committed = self.store.forget(old['id'], 1)
        self.assertEqual(old_committed, {'id': old['id'], 'status': 'deleted', 'revision': 2})
        snapshot = copy.deepcopy(self.backend.documents)
        refusals = (
            ('different request id', lambda: self.store.forget(
                ident, 1, request_id='forget-other', actor='agent:a')),
            ('different actor', lambda: self.store.forget(
                ident, 1, request_id='forget-first', actor='agent:b')),
            ('no actor', lambda: self.store.forget(
                ident, 1, request_id='forget-first')),
            ('newer revision', lambda: self.store.forget(
                ident, 2, request_id='forget-first', actor='agent:a')),
            ('unrelated active target reusing id', lambda: self.store.forget(
                other, 1, request_id='forget-first', actor='agent:a')),
            ('old tombstone with request id', lambda: self.store.forget(
                old['id'], 1, request_id='forget-old', actor='agent:a')),
        )
        for label, action in refusals:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, '^memory not available$') as error:
                    action()
                self.assertEqual(str(error.exception), 'memory not available')
                self.assertEqual(self.backend.documents, snapshot)
        self.assertEqual(self.store.forget(ident, 1, request_id='forget-first', actor='agent:a'),
                         committed)
        self.assertEqual(self.backend.documents, snapshot)
        self.assertEqual(self.backend.documents[other]['_source']['state'], 'active')

    def test_tampered_scope_target_revision_operation_receipt_is_not_confirmed(self):
        record = self.remember(request_id='create-tamper')
        ident = record['id']
        committed = self.store.forget(ident, 1, request_id='forget-tamper', actor='agent:a')
        original = copy.deepcopy(self.backend.documents[ident])
        row = self.backend.documents[ident]['_source']
        tamperings = (
            ('receipt scope', row['retention_receipt'], 'scope', {'namespace': 'vm', 'workspace': 'other'}),
            ('receipt target', row['retention_receipt'], 'target', 'f' * 32),
            ('receipt expected revision', row['retention_receipt'], 'expected_revision', 2),
            ('receipt revision', row['retention_receipt'], 'revision', 3),
            ('receipt operation', row['retention_receipt'], 'operation', 'correct'),
            ('receipt actor', row['retention_receipt'], 'actor', 'agent:b'),
            ('receipt digest', row['retention_receipt'], 'digest', 'e' * 64),
            ('receipt version', row['retention_receipt'], 'contract_version', 'other'),
            ('request token', row, 'retention_request_id', 'e' * 64),
            ('tombstone revision', row, 'revision', 3),
        )
        for label, holder, key, value in tamperings:
            with self.subTest(label=label):
                saved = holder[key]
                holder[key] = value
                with self.assertRaisesRegex(ValueError, '^memory not available$'):
                    self.store.forget(ident, 1, request_id='forget-tamper', actor='agent:a')
                holder[key] = saved
        row['content'] = 'Copper Orchid synthetic tampered canary.'
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.store.forget(ident, 1, request_id='forget-tamper', actor='agent:a')
        self.backend.documents[ident] = original
        self.assertEqual(self.store.forget(ident, 1, request_id='forget-tamper', actor='agent:a'),
                         committed)

        other_backend = OpenSearchFixture()
        other = OpenSearchAuthority(other_backend, self.provider, 'vm', 'other')
        other.initialize()
        moved = copy.deepcopy(original)
        moved['_source']['workspace'] = 'other'
        other_backend.documents[ident] = moved
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            other.forget(ident, 1, request_id='forget-tamper', actor='agent:a')
        self.assertEqual(other_backend.documents[ident], moved)

    def test_lost_acknowledgement_commits_once_and_replays_after_restart(self):
        record = self.remember(request_id='create-lost')
        ident = record['id']
        request = self.backend._request
        state = {'drop': True, 'commits': 0}

        def lost_acknowledgement(method, path, body=None, **kwargs):
            reply = request(method, path, body, **kwargs)
            if method == 'PUT' and path.startswith('/_doc/' + ident):
                state['commits'] += 1
                if state['drop']:
                    state['drop'] = False
                    raise RuntimeError('synthetic lost acknowledgement after commit')
            return reply

        with patch.object(self.backend, '_request', side_effect=lost_acknowledgement):
            with self.assertRaisesRegex(RuntimeError, 'lost acknowledgement'):
                self.store.forget(ident, 1, request_id='forget-lost', actor='agent:a')
        row = self.backend.documents[ident]['_source']
        self.assertEqual((row['state'], row['revision']), ('forgotten', 2))
        self.assertEqual(row['retention_receipt']['target'], ident)
        committed_seq = self.backend.documents[ident]['_seq_no']
        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        with patch.object(self.backend, '_request', side_effect=lost_acknowledgement):
            replayed = reopened.forget(ident, 1, request_id='forget-lost', actor='agent:a')
        self.assertEqual((replayed['status'], replayed['revision']), ('deleted', 2))
        self.assertEqual(replayed['receipt']['target'], ident)
        self.assertEqual(state['commits'], 1)
        self.assertEqual(self.backend.documents[ident]['_seq_no'], committed_seq)
        self.assertEqual(reopened.forget(ident, 1, request_id='forget-lost', actor='agent:a'), replayed)
        self.assertEqual(state['commits'], 1)
        self.assertEqual(self.backend.documents[ident]['_seq_no'], committed_seq)

    def test_outage_before_commit_leaves_no_receipt_and_same_retry_commits_once(self):
        record = self.remember(request_id='create-outage')
        ident = record['id']
        before = copy.deepcopy(self.backend.documents)
        request = self.backend._request
        state = {'offline': True, 'commits': 0}

        def outage(method, path, body=None, **kwargs):
            if state['offline'] and method == 'PUT' and path.startswith('/_doc/' + ident):
                raise RuntimeError('synthetic authority outage before commit')
            reply = request(method, path, body, **kwargs)
            if method == 'PUT' and path.startswith('/_doc/' + ident):
                state['commits'] += 1
            return reply

        with patch.object(self.backend, '_request', side_effect=outage):
            with self.assertRaisesRegex(RuntimeError, 'outage before commit'):
                self.store.forget(ident, 1, request_id='forget-outage', actor='agent:a')
            claims = [doc for doc in self.backend.documents.values()
                      if doc['_source'].get('state') == 'forget_claim']
            self.assertEqual(len(claims), 1)
            self.assertEqual(claims[0]['_source']['retention_request_id'],
                             self.store._forget_request_token('forget-outage'))
            self.assertEqual(self.backend.documents[ident], before[ident])
            self.assertEqual(self.backend.documents[ident]['_source']['state'], 'active')
            self.assertNotIn('retention_receipt', self.backend.documents[ident]['_source'])
            self.assertNotIn('retention_request_id', self.backend.documents[ident]['_source'])
            state['offline'] = False
            first = self.store.forget(ident, 1, request_id='forget-outage', actor='agent:a')
            replay = self.store.forget(ident, 1, request_id='forget-outage', actor='agent:a')
        self.assertEqual(first, replay)
        self.assertEqual((first['status'], first['revision']), ('deleted', 2))
        self.assertEqual(state['commits'], 1)
        self.assertEqual(self.backend.documents[ident]['_source']['state'], 'forgotten')
        self.assertEqual(len([doc for doc in self.backend.documents.values()
                              if doc['_source'].get('state') == 'forget_claim']), 1)

    def test_racing_identical_request_ids_confirm_once_with_one_mutation(self):
        record = self.remember('Copper Orchid race synthetic payload.', request_id='create-race')
        ident = record['id']
        backend_lock = Lock()
        request = self.backend._request
        commits = []

        def locked_request(method, path, body=None, **kwargs):
            with backend_lock:
                reply = request(method, path, body, **kwargs)
                if method == 'PUT' and path.startswith('/_doc/' + ident):
                    commits.append(copy.deepcopy(reply))
                return reply

        stores = [OpenSearchAuthority(self.backend, self.provider, 'vm', 'default') for _ in range(2)]
        for store in stores:
            store.initialize()
        barrier = Barrier(2)
        patches = []
        for store in stores:
            write = store._write

            def synchronized_write(write_id, row, previous=None, *, write=write):
                barrier.wait(timeout=10)
                return write(write_id, row, previous)

            patcher = patch.object(store, '_write', side_effect=synchronized_write)
            patcher.start()
            patches.append(patcher)
        self.addCleanup(lambda: [patcher.stop() for patcher in patches])
        with patch.object(self.backend, '_request', side_effect=locked_request):
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(
                    lambda store: store.forget(ident, 1, request_id='forget-race', actor='agent:a'),
                    stores))
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(commits), 1)
        self.assertEqual((results[0]['status'], results[0]['revision']), ('deleted', 2))
        self.assertEqual(self.backend.documents[ident]['_source']['state'], 'forgotten')
        self.assertEqual(self.backend.documents[ident]['_source']['revision'], 2)
        self.assertEqual(self.backend.documents[ident]['_source']['retention_receipt']['target'], ident)

    def test_racing_distinct_request_ids_do_not_overwrite_the_winner_receipt(self):
        record = self.remember('Silver Orchid race synthetic payload.', request_id='create-race-2')
        ident = record['id']
        backend_lock = Lock()
        request = self.backend._request
        commits = []

        def locked_request(method, path, body=None, **kwargs):
            with backend_lock:
                reply = request(method, path, body, **kwargs)
                if method == 'PUT' and path.startswith('/_doc/' + ident):
                    commits.append(copy.deepcopy(reply))
                return reply

        stores = [OpenSearchAuthority(self.backend, self.provider, 'vm', 'default') for _ in range(2)]
        for store in stores:
            store.initialize()
        barrier = Barrier(2)
        patches = []
        for store in stores:
            write = store._write

            def synchronized_write(write_id, row, previous=None, *, write=write):
                barrier.wait(timeout=10)
                return write(write_id, row, previous)

            patcher = patch.object(store, '_write', side_effect=synchronized_write)
            patcher.start()
            patches.append(patcher)
        self.addCleanup(lambda: [patcher.stop() for patcher in patches])
        with patch.object(self.backend, '_request', side_effect=locked_request):
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(store.forget, ident, 1,
                                          request_id=f'forget-race-{index}', actor='agent:a')
                           for index, store in enumerate(stores)]
                outcomes = []
                for future in futures:
                    try:
                        outcomes.append(future.result(timeout=10))
                    except WriteConflict as error:
                        outcomes.append(error)
        winners = [item for item in outcomes if isinstance(item, dict)]
        conflicts = [item for item in outcomes if isinstance(item, WriteConflict)]
        self.assertEqual((len(winners), len(conflicts)), (1, 1))
        self.assertEqual(len(commits), 1)
        stored = self.backend.documents[ident]['_source']
        self.assertEqual(stored['retention_receipt']['target'], ident)
        winner_request = winners[0]['request_id']
        self.assertEqual(winners[0]['receipt'], stored['retention_receipt'])
        loser_request = next(value for value in ('forget-race-0', 'forget-race-1')
                             if value != winner_request)
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.store.forget(ident, 1, request_id=loser_request, actor='agent:a')

    def test_forget_receipt_is_read_only_and_validates_exact_binding(self):
        first = self.remember('Copper Orchid reconcile target.', request_id='create-reconcile')
        second = self.remember('Silver Orchid remaining target.', request_id='create-remaining')
        legacy = self.remember('Amber Orchid legacy target.', request_id='create-legacy')
        ident, other = first['id'], second['id']
        committed = self.store.forget(ident, 1, request_id='forget-reconcile', actor='agent:a')
        legacy_commit = self.store.forget(legacy['id'], 1)
        self.assertEqual(legacy_commit['status'], 'deleted')
        snapshot = copy.deepcopy(self.backend.documents)
        seq = {key: doc['_seq_no'] for key, doc in self.backend.documents.items()}
        calls = []
        request = self.backend._request

        def counted(method, path, body=None, **kwargs):
            calls.append((method, path))
            return request(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=counted):
            self.assertEqual(self.store.forget_receipt(
                ident, 1, 'forget-reconcile', actor='agent:a'), committed)
            refusals = (
                lambda: self.store.forget_receipt(ident, 1, 'forget-other', actor='agent:a'),
                lambda: self.store.forget_receipt(ident, 1, 'forget-reconcile', actor='agent:b'),
                lambda: self.store.forget_receipt(ident, 1, 'forget-reconcile'),
                lambda: self.store.forget_receipt(ident, 2, 'forget-reconcile', actor='agent:a'),
                lambda: self.store.forget_receipt(ident, True, 'forget-reconcile', actor='agent:a'),
                lambda: self.store.forget_receipt(other, 1, 'forget-reconcile', actor='agent:a'),
                lambda: self.store.forget_receipt(other, 1, 'not-committed', actor='agent:a'),
                lambda: self.store.forget_receipt('f' * 32, 1, 'forget-reconcile', actor='agent:a'),
                lambda: self.store.forget_receipt(legacy['id'], 1, 'forget-legacy', actor='agent:a'),
            )
            for refuse in refusals:
                with self.assertRaises(ValueError):
                    refuse()
            self.assertEqual(self.backend.documents, snapshot)
            self.assertFalse(any(method == 'PUT' for method, _ in calls))

            row = self.backend.documents[ident]['_source']
            tampers = (
                ('scope', row['retention_receipt'], 'scope', {'namespace': 'vm', 'workspace': 'other'}),
                ('target', row['retention_receipt'], 'target', other),
                ('expected revision', row['retention_receipt'], 'expected_revision', 2),
                ('revision', row['retention_receipt'], 'revision', 3),
                ('operation', row['retention_receipt'], 'operation', 'correct'),
                ('actor', row['retention_receipt'], 'actor', 'agent:b'),
                ('digest', row['retention_receipt'], 'digest', 'e' * 64),
                ('version', row['retention_receipt'], 'contract_version', 'other'),
                ('token', row, 'retention_request_id', 'e' * 64),
                ('revision field', row, 'revision', 3),
            )
            for label, holder, key, value in tampers:
                with self.subTest(label=label):
                    saved = holder[key]
                    holder[key] = value
                    with self.assertRaisesRegex(ValueError, '^memory not available$'):
                        self.store.forget_receipt(ident, 1, 'forget-reconcile', actor='agent:a')
                    holder[key] = saved
            row['content'] = 'Copper Orchid tampered content.'
            with self.assertRaisesRegex(ValueError, '^memory not available$'):
                self.store.forget_receipt(ident, 1, 'forget-reconcile', actor='agent:a')
            del row['content']
            self.assertEqual(self.backend.documents, snapshot)
            self.assertEqual({key: doc['_seq_no'] for key, doc in self.backend.documents.items()}, seq)
            self.assertFalse(any(method == 'PUT' for method, _ in calls))

    def test_tampered_claim_document_fails_closed_without_tombstone(self):
        record = self.remember('Orchid claim tamper fixture.', request_id='create-claim-tamper')
        ident = record['id']
        token = self.store._forget_request_token('claim-tamper')
        receipt = self.store._forget_receipt(ident, 1, 'agent:a', token)
        self.store._claim_forget(ident, 1, 'agent:a', token, receipt)
        snapshot = copy.deepcopy(self.backend.documents)
        claim_id = self.store._forget_claim_id(token)
        row = self.backend.documents[claim_id]['_source']
        missing = object()
        tampers = (
            ('state', row, 'state', 'active'),
            ('scope', row['retention_receipt'], 'scope', {'namespace': 'vm', 'workspace': 'other'}),
            ('target', row['retention_receipt'], 'target', 'f' * 32),
            ('actor', row['retention_receipt'], 'actor', 'agent:b'),
            ('digest', row['retention_receipt'], 'digest', 'e' * 64),
            ('token', row, 'retention_request_id', 'e' * 64),
            ('extra field', row, 'content', 'tampered content'),
        )
        for label, holder, key, value in tampers:
            with self.subTest(label=label):
                saved = holder.get(key, missing)
                holder[key] = value
                with self.assertRaisesRegex(RuntimeError, 'invalid OpenSearch forget claim'):
                    self.store.forget(ident, 1, request_id='claim-tamper', actor='agent:a')
                if saved is missing:
                    del holder[key]
                else:
                    holder[key] = saved
                self.assertEqual(self.backend.documents[ident], snapshot[ident])
                self.assertEqual(self.backend.documents[claim_id], snapshot[claim_id])
        self.assertEqual(self.backend.documents, snapshot)

    def test_concurrent_cross_target_request_id_reuse_mutates_at_most_one_target(self):
        first = self.remember('Copper Orchid cross-target A.', request_id='create-cross-a')
        second = self.remember('Silver Orchid cross-target B.', request_id='create-cross-b')
        ids = (first['id'], second['id'])
        lock = Lock()
        barrier = Barrier(2, timeout=10)
        commit_puts = []
        original = self.backend._request

        def racing(method, path, body=None, **kwargs):
            if method == 'PUT' and path.startswith('/_create/'):
                barrier.wait()
                with lock:
                    return original(method, path, body, **kwargs)
            with lock:
                reply = original(method, path, body, **kwargs)
                if method == 'PUT' and path.startswith('/_doc/'):
                    commit_puts.append((path, copy.deepcopy(reply)))
                return reply

        with patch.object(self.backend, '_request', side_effect=racing):
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(self.store.forget, ident, 1,
                                          request_id='shared-operation', actor='agent:a')
                           for ident in ids]
                outcomes = []
                for future in futures:
                    try:
                        outcomes.append(('confirmed', future.result(timeout=10)))
                    except ValueError as error:
                        outcomes.append(('refused', str(error)))
        confirmed = [item for item in outcomes if item[0] == 'confirmed']
        refused = [item for item in outcomes if item[0] == 'refused']
        self.assertEqual((len(confirmed), len(refused)), (1, 1))
        self.assertEqual(refused[0][1], 'memory not available')
        self.assertEqual(len(commit_puts), 1)
        winner = confirmed[0][1]
        winner_id = winner['id']
        loser_id = next(ident for ident in ids if ident != winner_id)
        self.assertEqual((winner['status'], winner['request_id']), ('deleted', 'shared-operation'))
        winner_row = self.backend.documents[winner_id]['_source']
        loser_row = self.backend.documents[loser_id]['_source']
        self.assertEqual((winner_row['state'], winner_row['revision']), ('forgotten', 2))
        self.assertEqual(winner_row['retention_receipt']['target'], winner_id)
        self.assertEqual((loser_row['state'], loser_row['revision']), ('active', 1))
        self.assertNotIn('retention_receipt', loser_row)
        self.assertNotIn('retention_request_id', loser_row)
        if winner_id == ids[0]:
            self.assertEqual(loser_row['content'], 'Silver Orchid cross-target B.')
        else:
            self.assertEqual(loser_row['content'], 'Copper Orchid cross-target A.')
        claims = [doc for doc in self.backend.documents.values()
                  if doc['_source'].get('state') == 'forget_claim']
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]['_source']['retention_receipt']['target'], winner_id)
        self.assertEqual(claims[0]['_source']['retention_receipt']['digest'],
                         winner_row['retention_receipt']['digest'])
        snapshot = copy.deepcopy(self.backend.documents)
        self.assertEqual(self.store.forget_receipt(
            winner_id, 1, 'shared-operation', actor='agent:a'), winner)
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.store.forget_receipt(loser_id, 1, 'shared-operation', actor='agent:a')
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.store.forget(loser_id, 1, request_id='shared-operation', actor='agent:a')
        self.assertEqual(self.backend.documents, snapshot)

    def test_client_forget_omits_request_id_for_old_authority_compatibility(self):
        client = object.__new__(AuthorityClient)
        with patch.object(AuthorityClient, 'call', return_value={'status': 'deleted'}) as call:
            client.forget('a' * 32, expected_revision=1)
            call.assert_called_with('memory_forget', {'id': 'a' * 32, 'expected_revision': 1})
            client.forget('a' * 32, expected_revision=1, request_id='caller-operation')
            call.assert_called_with('memory_forget', {
                'id': 'a' * 32, 'expected_revision': 1, 'request_id': 'caller-operation',
            })


class ForgetReceiptMcpTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.provider = Embeddings()
        self.store = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        self.store.initialize()
        self.credentials = AuthorityCredentials(_READ, _WRITE, 'default')

    def post(self, client, method, params, token):
        return client.post('/mcp', headers={
            'Accept': 'application/json, text/event-stream',
            'Authorization': 'Bearer ' + token,
        }, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})

    def call(self, client, name, arguments, token):
        response = self.post(client, 'tools/call', {'name': name, 'arguments': arguments}, token)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()['result']
        if not result.get('isError') and 'structuredContent' not in result:
            result['structuredContent'] = json.loads(result['content'][0]['text'])
        return result

    def data(self, result):
        self.assertFalse(result.get('isError'), result)
        return result.get('structuredContent') or json.loads(result['content'][0]['text'])

    def client(self, store=None, credentials=None):
        app = create_authority_app(store or self.store, credentials or self.credentials)
        return TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345))

    def test_schema_backward_compatibility_and_authorized_replay_after_restart(self):
        first = self.store.remember('Copper Orchid no-id fixture.', 'synthetic', request_id='mcp-old')
        second = self.store.remember('Silver Orchid receipt fixture.', 'synthetic', request_id='mcp-new')
        with self.client() as client:
            listing = self.post(client, 'tools/list', {}, _READ).json()['result']['tools']
            forget = next(tool for tool in listing if tool['name'] == 'memory_forget')
            schema = forget['inputSchema']
            self.assertEqual(set(schema['properties']), {'id', 'expected_revision', 'request_id'})
            self.assertEqual(set(schema['required']), {'id', 'expected_revision'})
            self.assertFalse(schema.get('additionalProperties', True))
            old = self.data(self.call(client, 'memory_forget', {
                'id': first['id'], 'expected_revision': 1,
            }, _WRITE))
            self.assertEqual(old, {'id': first['id'], 'status': 'deleted', 'revision': 2})
            self.assertEqual(set(self.backend.documents[first['id']]['_source']),
                             _OLD_TOMBSTONE_KEYS)
            self.assertTrue(self.call(client, 'memory_forget', {
                'id': first['id'], 'expected_revision': 1, 'request_id': 'late-old-id',
            }, _WRITE)['isError'])
            self.assertTrue(self.call(client, 'memory_forget', {
                'id': second['id'], 'expected_revision': 1, 'request_id': 'mcp-receipt',
            }, _READ)['isError'])
            committed = self.data(self.call(client, 'memory_forget', {
                'id': second['id'], 'expected_revision': 1, 'request_id': 'mcp-receipt',
            }, _WRITE))
        self.assertEqual((committed['status'], committed['revision']), ('deleted', 2))
        self.assertEqual(committed['request_id'], 'mcp-receipt')
        self.assertEqual(set(committed['receipt']), _RECEIPT_KEYS)
        self.assertNotIn('Silver Orchid receipt fixture.', json.dumps(committed))
        snapshot = copy.deepcopy(self.backend.documents)
        seq = self.backend.documents[second['id']]['_seq_no']
        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        with self.client(store=reopened) as client:
            with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
                replayed = self.data(self.call(client, 'memory_forget', {
                    'id': second['id'], 'expected_revision': 1, 'request_id': 'mcp-receipt',
                }, _WRITE))
                self.assertEqual(replayed, committed)
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': second['id'], 'expected_revision': 1, 'request_id': 'mcp-receipt',
                }, _READ)['isError'])
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': second['id'], 'expected_revision': 1, 'request_id': 'wrong-request',
                }, _WRITE)['isError'])
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': second['id'], 'expected_revision': 2, 'request_id': 'mcp-receipt',
                }, _WRITE)['isError'])
                self.assertFalse(any(call.args[0] == 'PUT' for call in requests.call_args_list))
        self.assertEqual(self.backend.documents, snapshot)
        self.assertEqual(self.backend.documents[second['id']]['_seq_no'], seq)

    def test_lost_mcp_response_reconciles_after_restart_without_duplicate_write(self):
        record = self.store.remember('Amber Orchid lost response fixture.', 'synthetic')
        ident = record['id']
        request = self.backend._request
        state = {'drop': True, 'commits': 0}

        def drop_response(method, path, body=None, **kwargs):
            reply = request(method, path, body, **kwargs)
            if method == 'PUT' and path.startswith('/_doc/' + ident):
                state['commits'] += 1
                if state['drop']:
                    state['drop'] = False
                    raise RuntimeError('synthetic transport loss after commit')
            return reply

        with patch.object(self.backend, '_request', side_effect=drop_response):
            with self.client() as client:
                failed = self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'mcp-lost',
                }, _WRITE)
                self.assertTrue(failed['isError'])
        row = self.backend.documents[ident]['_source']
        self.assertEqual((row['state'], row['revision']), ('forgotten', 2))
        self.assertEqual(row['retention_receipt']['target'], ident)
        seq = self.backend.documents[ident]['_seq_no']
        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        with patch.object(self.backend, '_request', side_effect=drop_response):
            with self.client(store=reopened) as client:
                confirmed = self.data(self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'mcp-lost',
                }, _WRITE))
                self.assertEqual(confirmed, self.data(self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'mcp-lost',
                }, _WRITE)))
        self.assertEqual((confirmed['status'], confirmed['revision']), ('deleted', 2))
        self.assertEqual(state['commits'], 1)
        self.assertEqual(self.backend.documents[ident]['_seq_no'], seq)
        self.assertEqual(self.backend.documents[ident]['_source'], row)

    def test_replay_preserves_authorization_actor_scope_and_revocation(self):
        class TwoWriters:
            writer_label = 'two-writers'

            def __init__(self):
                self.active = {_READ, _WRITE, _WRITE_B}
                self.workspace = 'default'

            def authenticate(self, token, workspace=None):
                if token not in self.active or workspace != self.workspace:
                    raise AuthenticationError('unauthorized')
                return 'read' if token == _READ else 'write'

            def authenticate_principal(self, token, workspace):
                if token not in self.active or workspace != self.workspace:
                    raise AuthenticationError('unauthorized')
                if token == _READ:
                    return Principal('principal-read', 'reader', 'deploy', workspace, 'agent', 'cred-r')
                principal = 'principal-a' if token == _WRITE else 'principal-b'
                return Principal(principal, principal, 'deploy', workspace, 'read-write', 'cred-' + principal)

        credentials = TwoWriters()
        record = self.store.remember('Copper Orchid actor fixture.', 'synthetic', request_id='actor-create')
        ident = record['id']
        with self.client(credentials=credentials) as client:
            committed = self.data(self.call(client, 'memory_forget', {
                'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
            }, _WRITE))
        self.assertEqual(committed['receipt']['actor'], 'principal-a')
        snapshot = copy.deepcopy(self.backend.documents)
        seq = self.backend.documents[ident]['_seq_no']
        with self.client(credentials=credentials) as client:
            with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
                }, _WRITE_B)['isError'])
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
                }, _READ)['isError'])
                for token in (_WRITE_B, _READ):
                    self.assertTrue(self.call(client, 'memory_forget_receipt', {
                        'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
                    }, token)['isError'])
                self.assertEqual(self.data(self.call(client, 'memory_forget_receipt', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
                }, _WRITE)), committed)
                spoof = client.post('/mcp', headers={
                    'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + _WRITE,
                    'x-palimpsest-workspace': 'default',
                }, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                        'params': {'name': 'memory_forget', 'arguments': {
                            'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget'}}})
                self.assertEqual(spoof.status_code, 403)
                self.assertFalse(any(call.args[0] == 'PUT' for call in requests.call_args_list))
            self.assertEqual(self.backend.documents, snapshot)
            self.assertEqual(self.data(self.call(client, 'memory_forget', {
                'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
            }, _WRITE)), committed)
            credentials.active.remove(_WRITE)
            revoked = self.post(client, 'tools/call', {'name': 'memory_forget', 'arguments': {
                'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
            }}, _WRITE)
            self.assertEqual(revoked.status_code, 401)
            revoked_receipt = self.post(client, 'tools/call', {'name': 'memory_forget_receipt',
                'arguments': {'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget'},
            }, _WRITE)
            self.assertEqual(revoked_receipt.status_code, 401)
        self.assertEqual(self.backend.documents, snapshot)
        self.assertEqual(self.backend.documents[ident]['_seq_no'], seq)

    def test_direct_identical_forget_replay_does_not_duplicate_confirmed_audit(self):
        from palimpsest.opensearch_audit import OpenSearchAuditChain
        from tests.test_opensearch_aggregate import Fixture as AuditBackend

        chain = OpenSearchAuditChain(AuditBackend(), 'vm', 'default')
        chain.initialize()
        record = self.store.remember('Synthetic replay audit.', 'synthetic')
        app = create_authority_app(self.store, self.credentials, audit_chain=chain)
        args = {'id': record['id'], 'expected_revision': 1, 'request_id': 'replay-audit'}
        with TestClient(app, base_url='http://127.0.0.1:15301',
                        client=('127.0.0.1', 12345)) as client:
            first = self.data(self.call(client, 'memory_forget', args, _WRITE))
            second = self.data(self.call(client, 'memory_forget', args, _WRITE))
        self.assertEqual(first, second)
        self.assertEqual([(e['operation'], e['outcome']) for e in chain.read()],
                         [('forget', 'confirmed')])

    def test_mcp_read_only_receipt_reconciliation_never_audits_or_mutates(self):
        from palimpsest.opensearch_audit import OpenSearchAuditChain
        from tests.test_opensearch_aggregate import Fixture as AuditBackend

        audit_backend = AuditBackend()
        chain = OpenSearchAuditChain(audit_backend, 'vm', 'default')
        chain.initialize()
        record = self.store.remember('Copper Orchid audit reconciliation fixture.', 'synthetic',
                                     request_id='audit-create')
        ident = record['id']
        app = create_authority_app(self.store, self.credentials, audit_chain=chain)
        with TestClient(app, base_url='http://127.0.0.1:15301',
                        client=('127.0.0.1', 12345)) as client:
            listing = self.post(client, 'tools/list', {}, _WRITE).json()['result']['tools']
            receipt_tool = next(tool for tool in listing if tool['name'] == 'memory_forget_receipt')
            self.assertIs(receipt_tool['annotations']['readOnlyHint'], True)
            schema = receipt_tool['inputSchema']
            self.assertEqual(set(schema['required']), {'id', 'expected_revision', 'request_id'})
            self.assertEqual(set(schema['properties']), {'id', 'expected_revision', 'request_id'})
            self.assertFalse(schema['additionalProperties'])
            self.assertEqual(chain.read(), [])
            with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
                self.assertTrue(self.call(client, 'memory_forget_receipt', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'not-committed',
                }, _WRITE)['isError'])
                self.assertTrue(self.call(client, 'memory_forget_receipt', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'not-committed',
                }, _READ)['isError'])
                self.assertFalse(any(call.args[0] == 'PUT' for call in requests.call_args_list))
            self.assertEqual(chain.read(), [])
            committed = self.data(self.call(client, 'memory_forget', {
                'id': ident, 'expected_revision': 1, 'request_id': 'audit-forget',
            }, _WRITE))
            events = chain.read()
            self.assertEqual([(e['operation'], e['outcome']) for e in events],
                             [('forget', 'confirmed')])
            snapshot = copy.deepcopy(self.backend.documents)
            seq = {key: doc['_seq_no'] for key, doc in self.backend.documents.items()}
            with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
                self.assertEqual(self.data(self.call(client, 'memory_forget_receipt', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'audit-forget',
                }, _WRITE)), committed)
                refusals = (
                    {'id': ident, 'expected_revision': 1, 'request_id': 'other-request'},
                    {'id': ident, 'expected_revision': 2, 'request_id': 'audit-forget'},
                    {'id': ident, 'expected_revision': 1, 'request_id': 'audit-forget',
                     'actor': 'forged'},
                )
                for arguments in refusals:
                    result = self.call(client, 'memory_forget_receipt', arguments, _WRITE)
                    if 'actor' in arguments:
                        self.assertEqual(result.get('isError', False), True)
                    else:
                        self.assertTrue(result['isError'])
                self.assertFalse(any(call.args[0] == 'PUT' for call in requests.call_args_list))
            self.assertEqual(self.backend.documents, snapshot)
            self.assertEqual({key: doc['_seq_no'] for key, doc in self.backend.documents.items()}, seq)
            events = chain.read()
            self.assertEqual([(e['operation'], e['outcome']) for e in events],
                             [('forget', 'confirmed')])
            self.assertFalse(any(e['operation'] == 'forget_receipt' for e in events))


if __name__ == '__main__':
    unittest.main(verbosity=2)
