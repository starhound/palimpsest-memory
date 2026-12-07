"""Scoped module acceptance and the enabled canonical composition contract."""
import json
import sqlite3
import unittest
import uuid
from contextlib import contextmanager
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.retrieval import negative_match
from tests import test_query_support
from tests.test_query_expansion import POLICY, QUERY


def assert_v2_attribution_event(case, event, query, memory_id, name, principal, result_count=1, *, as_of=None):
    """The retrieval-attribution-v2 contract for one persisted attribution row.

    The legacy ``query`` column carries finite versioned metadata only: no raw
    query text, a server-keyed HMAC commitment to the exact original query
    (not the expanded one) bound to scope and principal, and the admitted
    result count. Attribution IDs derive from that commitment, so they are
    not an unkeyed query-guessing oracle. Returns the verified commitment.
    """
    from palimpsest.attribution_key import query_commitment
    payload = event['query']
    case.assertNotIn(query, payload)
    case.assertNotIn(QUERY, payload)
    metadata = json.loads(payload)
    fields = {'policy_version', 'query_hash', 'result_count', 'retention_policy', 'threshold_version'}
    if as_of is not None:
        fields.add('as_of')
        case.assertEqual(metadata.get('as_of'), as_of)
    case.assertEqual(set(metadata), fields)
    case.assertEqual(metadata['policy_version'], 'retrieval-attribution-v2')
    case.assertEqual(metadata['retention_policy'], 'explicit-scoped-purge-v1')
    case.assertEqual(metadata['result_count'], result_count)
    commitment = query_commitment(case.store, query, principal)
    case.assertTrue(commitment.startswith('hmac-sha256-v1:'))
    case.assertEqual(metadata['query_hash'], commitment)
    # Exact-query binding: any drift in the committed text changes the hash.
    case.assertNotEqual(metadata['query_hash'], query_commitment(case.store, query + ' ', principal))
    identity = f'{commitment}/{memory_id}/{name}'
    if as_of is not None:
        identity += f'/as_of/{as_of}'
    expected = str(uuid.uuid5(uuid.NAMESPACE_URL, identity))
    case.assertEqual((event['id'], event['namespace'], event['workspace'], event['memory_id'],
                      event['event'], event['request_key']),
                     (expected, case.store.namespace, case.store.workspace, memory_id, name,
                      expected + ':' + name))
    return commitment


@contextmanager
def inject_second_attribution_write_failure(store, message):
    """Connection-local fault: the second attribution append on any write
    connection opened while active aborts with ``message``.

    The fixture owns this fault. A persistent CREATE TRIGGER is an unknown
    main-schema object, which Service.dispatch extension admission refuses
    fail-closed (400, ExtensionCompatibilityError) before any attribution or
    audit write, so it never reaches the rollback path under test. A TEMP
    trigger exists only on the connection that creates it: main-schema
    admission stays clean, the fault dies with the connection, and recovery
    on the next request needs no cleanup that could leak into store state.
    """
    original = store._connection

    @contextmanager
    def faulted(write=False):
        with original(write=write) as db:
            if write:
                db.execute(f"""CREATE TEMP TRIGGER IF NOT EXISTS refuse_second_attribution_append
                    BEFORE INSERT ON attribution_events
                    WHEN (SELECT COUNT(*) FROM attribution_events) > 0
                    BEGIN SELECT RAISE(ABORT, '{message}'); END""")
            yield db

    with patch.object(store, '_connection', faulted):
        yield


class ExpansionCompositionTests(unittest.TestCase):
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember

    def call(self, operation, query=QUERY, **kwargs):
        if operation == 'context_packet':
            # These cases test composition/content, not serialized admission.
            kwargs.setdefault('budget', 20000)
        return getattr(self.service.improvements, operation)(
            query, principal=self.principal, expansion_policy=dict(POLICY), **kwargs)

    def rows(self, operation, response):
        return response['attributions' if operation == 'retrieval_attribution' else 'items']

    def events(self):
        with self.store._connection() as db:
            return [dict(r) for r in db.execute('SELECT * FROM attribution_events ORDER BY request_key')]

    def test_combined_actual_negative_filter_and_unchanged_content(self):
        fact = self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            with self.subTest(operation=operation):
                with patch('palimpsest.improvements.negative_match', wraps=negative_match) as gate:
                    response = self.call(operation, negative=['POSTGRESQL DATABASE'])
                self.assertTrue(response['abstained'])
                self.assertEqual(self.rows(operation, response), [])
                gate.assert_called_once_with(fact['content'], {'postgresql database'})
                self.assertEqual(self.events(), [])
                # Existing lexical negatives include prefix matching; retain
                # that behavior rather than imposing a new exact-term gate.
                self.assertTrue(self.call(operation, negative=['postgres database'])['abstained'])
                positive = self.call(operation, negative=['replication'])
                self.assertEqual(self.rows(operation, positive)[0]['content'], fact['content'])
                self.assertEqual(positive['query'], QUERY)
                self.assertEqual(self.rows(operation, positive)[0]['citation']['revision_id'], fact['id'])
                with self.store._connection(write=True) as db:
                    db.execute('DELETE FROM attribution_events')

    def test_original_query_reaches_both_phases_and_event_identity(self):
        fact = self.remember('Cedar postgresql database without replication')
        query = QUERY + ' without replication'
        with patch.object(self.store, '_search', wraps=self.store._search) as engine:
            response = self.call('retrieval_attribution', query, event='cited')
        self.assertEqual([c.args[0] for c in engine.call_args_list], [query, query])
        for c in engine.call_args_list:
            self.assertIs(c.kwargs['principal'], self.principal)
        self.assertEqual([r['id'] for r in response['attributions']], [fact['id']])
        self.assertEqual(response['attributions'][0]['content'], fact['content'])
        self.assertEqual(response['attributions'][0]['expansion_retrieval']['original_query'], query)
        self.assertEqual(len(self.events()), 1)
        commitment = assert_v2_attribution_event(self, self.events()[0], query, fact['id'], 'cited',
                                                 self.principal)
        self.assertEqual(response['attributions'][0]['attribution']['id'], self.events()[0]['id'])
        # The legacy unkeyed derivation is never issued for new authenticated events.
        self.assertNotEqual(response['attributions'][0]['attribution']['id'],
                            str(uuid.uuid5(uuid.NAMESPACE_URL, 'n/w/' + query + '/' + fact['id'] + '/cited')))
        # Idempotent replay: same principal, exact query and event is one row.
        replay = self.call('retrieval_attribution', query, event='cited')
        self.assertEqual(replay['attributions'][0]['attribution']['id'], self.events()[0]['id'])
        self.assertEqual(len(self.events()), 1)
        # Another event or another principal is a distinct, separately bound receipt.
        self.call('retrieval_attribution', query, event='supplied')
        other = Identity('other', 'other-deploy', 'w')
        foreign = self.service.improvements.retrieval_attribution(
            query, principal=other, expansion_policy=dict(POLICY), event='cited')
        self.assertEqual([r['id'] for r in foreign['attributions']], [fact['id']])
        events = self.events()
        self.assertEqual(len(events), 3)
        self.assertEqual(len({e['id'] for e in events}), 3)
        hashes = {json.loads(e['query'])['query_hash'] for e in events}
        self.assertEqual(len(hashes), 2)
        self.assertIn(commitment, hashes)
        assert_v2_attribution_event(self, next(e for e in events if e['id'] == foreign['attributions'][0]['attribution']['id']),
                                    query, fact['id'], 'cited', other)

    def test_exact_priority_is_not_topped_up_after_negative_filter(self):
        self.remember('Cedar postgresql database')
        self.remember(QUERY + ' excluded')
        for operation in ('retrieval_attribution', 'context_packet'):
            response = self.call(operation, negative=['excluded'])
            self.assertTrue(response['abstained'])
            self.assertEqual(self.rows(operation, response), [])
        self.assertEqual(self.events(), [])

    def test_finite_item_diagnostics_only_after_negative_and_budget_admission(self):
        self.remember('Cedar postgresql database')
        allowed = {'version', 'original_query', 'aliases', 'terms', 'rules', 'method',
                   'fallback_attempted', 'candidate_limit', 'max_work', 'max_sql_steps',
                   'max_evidence_chars', 'evidence_policy', 'candidate_window'}
        for operation in ('retrieval_attribution', 'context_packet'):
            response = self.call(operation)
            self.assertNotIn('expansion_retrieval', response)
            item = self.rows(operation, response)[0]
            meta = item['expansion_retrieval']
            self.assertEqual(set(meta), allowed)
            self.assertEqual(meta['original_query'], QUERY)
            self.assertEqual(meta['rules'], {'postgres-engine': ['postgres', 'postgresql']})
            self.assertEqual(item['retrieval_method'], 'bounded-query-expansion')
            self.assertNotIn('expansion_retrieval', json.dumps(self.call(operation, negative=['postgresql'])))
        before = self.events()
        with patch.object(self.store, 'search', wraps=self.store.search) as search:
            with self.assertRaisesRegex(ValueError, 'envelope'):
                self.call('context_packet', budget=1)
        search.assert_not_called()
        self.assertEqual(self.events(), before)
        # Context attribution remains an explicit supply event before packing.
        self.assertEqual(len(self.events()), 1)

    def test_trusted_local_without_principal_does_not_receive_policy_diagnostics(self):
        self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            kwargs = {'budget': 20000} if operation == 'context_packet' else {}
            response = getattr(self.service.improvements, operation)(
                QUERY, expansion_policy=POLICY, **kwargs)
            self.assertEqual(len(self.rows(operation, response)), 1)
            self.assertNotIn('expansion_retrieval', json.dumps(response))

    def test_scope_temporal_retention_and_no_filtered_diagnostics(self):
        good = self.remember('Cedar postgresql database')
        for field, value in (('namespace', 'other'), ('workspace', 'other'),
                             ('status', 'tombstoned'), ('status', 'deleted'),
                             ('category', 'secret'), ('source', 'canary'),
                             ('t_valid', '2999-01-01T00:00:00Z')):
            bad = self.remember('Cedar postgresql database HIDDEN_SENTINEL')
            with self.store._connection(write=True) as db:
                db.execute(f'UPDATE memories SET {field}=? WHERE id=?', (value, bad['id']))
        for visibility in ('private', 'agent'):
            self.remember('Cedar postgresql database PRIVATE_SENTINEL', visibility=visibility,
                          owner_agent='other', owner_deployment='other')
        expired = self.remember('Cedar postgresql database RETENTION_SENTINEL')
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO retention(fact_id,expires_at,policy) VALUES(?,?,?)',
                       (expired['id'], '2001-01-01T00:00:00Z', 'suppress'))
        for operation in ('retrieval_attribution', 'context_packet'):
            before = self.call(operation)
            self.assertEqual([r['id'] for r in self.rows(operation, before)], [good['id']])
            self.remember('Cedar postgresql database EXTRA_PRIVATE_SENTINEL', visibility='private',
                          owner_agent='other', owner_deployment='other')
            after = self.call(operation)
            before_rows = self.rows(operation, before)
            after_rows = self.rows(operation, after)
            self.assertEqual([r['id'] for r in before_rows], [r['id'] for r in after_rows])
            self.assertEqual([r['expansion_retrieval'] for r in before_rows],
                             [r['expansion_retrieval'] for r in after_rows])
            self.assertNotIn('SENTINEL', json.dumps(after))
        self.assertEqual({r['memory_id'] for r in self.events()}, {good['id']})

    def test_explicit_as_of_and_prefetch_reach_existing_store(self):
        good = self.remember('Cedar postgresql database')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET t_invalid='2002-01-01T00:00:00Z' WHERE id=?", (good['id'],))
        for operation in ('retrieval_attribution', 'context_packet'):
            self.assertTrue(self.call(operation)['abstained'])
            with patch.object(self.store, 'search', wraps=self.store.search) as search:
                response = self.call(operation, as_of='2001-06-01T00:00:00Z', prefetch=True)
            self.assertEqual([r['id'] for r in self.rows(operation, response)], [good['id']])
            self.assertTrue(search.call_args.kwargs['prefetch'])
            self.assertEqual(search.call_args.kwargs['as_of'], '2001-06-01T00:00:00Z')
        operational = self.remember('Cedar postgresql database', category='operational')
        self.assertTrue(self.call('context_packet', prefetch=True)['abstained'])
        self.assertEqual(self.call('context_packet')['items'][0]['id'], operational['id'])

    def test_invalid_policy_and_budget_fail_before_event_writes_and_recover(self):
        self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            kwargs = {'budget': 20000} if operation == 'context_packet' else {}
            for policy in ({}, dict(POLICY, version='v2'), dict(POLICY, aliases=['relay']),
                           dict(POLICY, max_work=1), dict(POLICY, max_sql_steps=1)):
                with self.assertRaises(ValueError):
                    getattr(self.service.improvements, operation)(
                        QUERY, expansion_policy=policy, principal=self.principal, **kwargs)
                self.assertEqual(self.events(), [])
        self.assertFalse(self.call('context_packet')['abstained'])

    def test_null_policy_preserves_legacy_output(self):
        self.remember(QUERY)
        for operation in ('retrieval_attribution', 'context_packet'):
            method = getattr(self.service.improvements, operation)
            kwargs = {'budget': 20000} if operation == 'context_packet' else {}
            self.assertEqual(method(QUERY, principal=self.principal, **kwargs),
                             method(QUERY, principal=self.principal, expansion_policy=None, **kwargs))

    def test_public_contract_composes_policy_with_negative_filter(self):
        fact = self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            kwargs = {'budget': 20000} if operation == 'context_packet' else {}
            response = self.service.dispatch(operation, {'query': QUERY, 'negative': ['postgresql'],
                'expansion_policy': POLICY, **kwargs}, principal=self.principal)
            self.assertTrue(response['abstained'])
            self.assertNotIn('expansion_retrieval', json.dumps(response))
        self.assertEqual(self.events(), [])
        for operation in ('retrieval_attribution', 'context_packet'):
            kwargs = {'budget': 20000} if operation == 'context_packet' else {}
            response = self.service.dispatch(operation, {'query': QUERY, 'negative': ['replication'],
                'expansion_policy': POLICY, **kwargs}, principal=self.principal)
            self.assertEqual([r['id'] for r in self.rows(operation, response)], [fact['id']])

    def test_attribution_writes_participate_in_caller_transaction(self):
        self.remember('Cedar postgresql database')
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with self.store.transaction():
                self.assertFalse(self.call('context_packet')['abstained'])
                self.assertEqual(len(self.events()), 1)
                raise RuntimeError('rollback')
        self.assertEqual(self.events(), [])
        self.assertIsNone(getattr(self.store._transaction_state, 'connection', None))
        self.assertFalse(self.call('context_packet')['abstained'])


    def test_principal_is_per_call_not_cached_from_previous_retrieval(self):
        owned = self.remember('Cedar postgresql database OWNED_SENTINEL', visibility='private',
                              owner_agent='agent', owner_deployment='deploy')
        other = Identity('other', 'other-deploy', 'w')
        for operation in ('retrieval_attribution', 'context_packet'):
            method = getattr(self.service.improvements, operation)
            kwargs = {'budget': 20000} if operation == 'context_packet' else {}
            first = method(QUERY, principal=self.principal, expansion_policy=POLICY, **kwargs)
            self.assertEqual([r['id'] for r in self.rows(operation, first)], [owned['id']])
            for principal in (other, None):
                response = method(QUERY, principal=principal, expansion_policy=POLICY, **kwargs)
                self.assertTrue(response['abstained'])
                self.assertNotIn('OWNED_SENTINEL', json.dumps(response))
                self.assertNotIn('expansion_retrieval', json.dumps(response))
            self.assertFalse(method(QUERY, principal=self.principal, expansion_policy=POLICY, **kwargs)['abstained'])

    def test_admission_and_event_writes_use_same_active_transaction(self):
        self.remember('Cedar postgresql database')
        original = self.store._search
        connections = []

        def observed(*args, **kwargs):
            db = getattr(self.store._transaction_state, 'connection', None)
            self.assertIsNotNone(db)
            self.assertTrue(db.in_transaction)
            connections.append(db)
            return original(*args, **kwargs)

        with self.store.transaction() as outer:
            with patch.object(self.store, '_search', side_effect=observed):
                self.assertFalse(self.call('context_packet')['abstained'])
            self.assertEqual(len(connections), 2)
            self.assertTrue(all(db is outer for db in connections))
            self.assertTrue(outer.in_transaction)
            self.assertEqual(len(self.events()), 1)

    def test_second_event_failure_rolls_back_slice_not_caller_transaction(self):
        self.remember('Cedar postgresql database first')
        self.remember('Cedar postgresql database second')
        with self.store.transaction() as db:
            db.execute("""CREATE TEMP TRIGGER refuse_second_attribution
                BEFORE INSERT ON attribution_events
                WHEN (SELECT COUNT(*) FROM attribution_events) > 0
                BEGIN SELECT RAISE(ABORT, 'injected second event failure'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected second event failure'):
                self.call('retrieval_attribution')
            self.assertEqual(self.events(), [])
            self.assertTrue(db.in_transaction)
            self.assertIs(self.store._transaction_state.connection, db)
            db.execute('DROP TRIGGER refuse_second_attribution')
            self.assertFalse(self.call('context_packet')['abstained'])
            self.assertEqual(len(self.events()), 2)
        self.assertEqual(len(self.events()), 2)

    def test_composed_path_keeps_literal_and_original_predicate_guards(self):
        for text in ('Cedar database /srv/engine:postgresql',
                     'Cedar database ./engine:postgresql',
                     'Cedar database ../engine:postgresql',
                     'Cedar database 「postgresql」', 'Cedar database 『postgresql』',
                     'Cedar database «postgresql»'):
            self.remember(text)
        for operation in ('retrieval_attribution', 'context_packet'):
            self.assertTrue(self.call(operation)['abstained'])
        self.assertEqual(self.events(), [])
        good = self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            for suffix in (' not encrypted', ' encryption key', ' without replication'):
                self.assertTrue(self.call(operation, QUERY + suffix)['abstained'])
            response = self.call(operation)
            self.assertEqual([r['id'] for r in self.rows(operation, response)], [good['id']])

    def test_forwarded_limits_and_budget_do_not_relax_expansion_bounds(self):
        self.remember('Cedar postgresql database')
        for limit in (True, 0, 101):
            with self.assertRaises(ValueError):
                self.call('retrieval_attribution', limit=limit)
        for budget in (True, False, 0, -1, 1.5):
            with self.assertRaises(ValueError):
                self.call('context_packet', budget=budget)
        self.assertEqual(self.events(), [])


if __name__ == '__main__':
    unittest.main()
