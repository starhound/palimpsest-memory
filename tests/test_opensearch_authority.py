import copy
import hashlib
import json
import threading
import unittest
from dataclasses import asdict
from unittest.mock import call, patch

from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from palimpsest.opensearch_relationship import RelationshipChain, RelationshipRecall


class Embeddings:
    model_id = 'fixture-v1'
    failed = False

    def embed(self, texts):
        if self.failed:
            raise RuntimeError('embedding offline')
        return EmbeddingBatch(self.model_id, 2, tuple((1., 0.) if 'Orchid' in t else (0., 1.) for t in texts))


class OpenSearchFixture:
    index = 'authority-fixture'
    dimension = 2
    vector_field = 'vector'
    _lifecycle_ack = NativeOpenSearchVectorStore._lifecycle_ack

    def __init__(self):
        self.mapping = None
        self.index_uuid = 'index-a'
        self.documents = {}
        self.next_sequence = 0
        self.stale: list[dict] | None = None
        self._write_lock = threading.Lock()

    def __getstate__(self):
        state = self.__dict__.copy()
        state.pop('_write_lock', None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._write_lock = threading.Lock()

    def _request(self, method, path, body=None, **kwargs):
        route, _, query = path.partition('?')
        if route == '/' and kwargs.get('root'):
            return {'cluster_name': 'authority-fixture', 'cluster_uuid': 'cluster-a',
                    'version': {'distribution': 'opensearch'}}
        if route == '':
            if method == 'PUT':
                assert body is not None
                self.mapping = copy.deepcopy(body['mappings'])
                return {'acknowledged': True}
            return {self.index: {'mappings': copy.deepcopy(self.mapping), 'aliases': {},
                    'settings': {'index': {'uuid': self.index_uuid, 'knn': 'true',
                                           'knn.derived_source.enabled': 'false'}}}} if self.mapping else {
                'status': 404, 'error': {'type': 'index_not_found_exception'}}
        if route == '/_mapping' and method == 'PUT':
            self.mapping['properties'].update(copy.deepcopy(body.get('properties', {})))
            if '_meta' in body:
                self.mapping['_meta'] = copy.deepcopy(body['_meta'])
            return {'acknowledged': True}
        if route == '/_search':
            hits = self.stale if self.stale is not None else list(self.documents.values())
            if body and ('sort' in body or body.get('track_total_hits') is False):
                filters = body['query']['bool']['filter']
                hits = [hit for hit in hits if all(
                    hit['_source'].get(key) == value for f in filters if 'term' in f for key, value in f['term'].items())]
                if 'post_filter' in body:
                    assert body['aggs'] == {'scope': {'filter': {'match_all': {}}}}
                    scope_count = len(hits)
                    sources = body['post_filter']['terms']['source']
                    hits = [hit for hit in hits if hit['_source']['source'] in sources]
                    matched_count = len(hits)
                if 'sort' in body:
                    hits.sort(key=lambda hit: hit['_source']['updated_at'], reverse=True)
                start = body.get('from', 0)
                hits = hits[start:start + body['size']]
            return {'timed_out': False, '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                    'hits': {'hits': copy.deepcopy(hits), **({'total': {'relation': 'eq', 'value': matched_count}}
                                                            if body and 'post_filter' in body else {})},
                    **({'aggregations': {'scope': {'doc_count': scope_count}}}
                       if body and 'post_filter' in body else {})}
        if route == '/_mget':
            assert body is not None
            return {'docs': [copy.deepcopy(self.documents.get(i, {'_id': i, '_index': self.index, 'found': False})) for i in body['ids']]}
        kind, ident = route.strip('/').split('/')
        with self._write_lock:
            previous = self.documents.get(ident)
            if method == 'GET':
                return copy.deepcopy(previous or {'_id': ident, '_index': self.index, 'found': False})
            if previous and (kind == '_create' or f'if_seq_no={previous["_seq_no"]}' not in query
                             or f'if_primary_term={previous["_primary_term"]}' not in query):
                raise WriteConflict('test CAS conflict')
            stored = copy.deepcopy(body)
            seq = self.next_sequence
            self.next_sequence += 1
            self.documents[ident] = {'found': True, '_id': ident, '_index': self.index,
                                     '_source': stored, '_seq_no': seq, '_primary_term': 1}
            return {'result': 'updated' if previous else 'created', '_index': self.index, '_id': ident,
                    '_seq_no': seq, '_primary_term': 1, '_shards': {'failed': 0, 'total': 1, 'successful': 1}}


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.provider = Embeddings()
        self.store = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        self.store.initialize()

    def remember(self):
        return self.store.remember('Copper Orchid is a test project.', 'test', request_id='create-1')

    def test_relationship_packet_uses_final_read_only(self):
        a = self.remember()['id']
        b = self.store.remember('Omitted witness body.', 'omitted-source')['id']
        ids = [a, b]
        first = [copy.deepcopy(self.backend.documents[ident]) for ident in ids]
        final = copy.deepcopy(first)
        # Test doubles distinguish the projection source without changing the traversal
        # inputs or CAS. Real document updates would advance the CAS token.
        final[0]['_source'].update(source='final-public-source', revision=4)
        final[1]['_source'].update(revision=7)
        candidates = {doc['_id']: (rank, doc['_seq_no'], doc['_primary_term'])
                      for rank, doc in enumerate(first, 1)}
        chain = RelationshipChain((a, b), ('omitted-bridge-label',), (0,))
        traversal = RelationshipRecall((a,), (chain,), 2, 1, ('result_limit',))

        for stale in (False, True):
            with self.subTest(stale=stale):
                readback = copy.deepcopy(final)
                if stale:
                    readback[1]['_seq_no'] += 1  # Same witness text, different CAS.
                with (patch.object(self.store, '_hits', return_value=candidates) as hits,
                      patch.object(self.store, 'verify') as verify,
                      patch.object(self.store, '_recall_docs', side_effect=[first, readback]) as reads,
                      patch.object(self.backend, '_request', side_effect=AssertionError('extra backend I/O')),
                      patch.object(self.store, '_read', side_effect=AssertionError('individual reread')),
                      patch.object(self.store, 'search', side_effect=AssertionError('ordinary search')),
                      patch.object(self.store, '_public', wraps=self.store._public) as public,
                      patch('palimpsest.opensearch_authority.recall_relationships', return_value=traversal) as walk):
                    packet = self.store._search_relationship_packet('Copper Orchid', limit=1, policy={})
                hits.assert_called_once()
                walk.assert_called_once()
                self.assertEqual(verify.call_args_list, [call(), call()])
                self.assertEqual(reads.call_args_list, [call(ids), call(ids)])
                projected = asdict(packet)
                if stale:
                    public.assert_not_called()
                    self.assertEqual(packet.rows, ())
                    self.assertEqual(packet.chains, ())
                    self.assertEqual(packet.retrieval_status, 'insufficient_evidence')
                    self.assertEqual(packet.abstention_reason, 'no_eligible_evidence')
                    self.assertEqual(packet.truncation_reasons, ('result_limit', 'witness_revalidation'))
                else:
                    public.assert_called_once_with(a, final[0]['_source'])
                    self.assertEqual(packet.rows, (self.store._public(a, final[0]['_source']),))
                    self.assertEqual(projected['chains'], (({'id': a, 'revision': 4}, {'id': b, 'revision': 7}),))
                    self.assertEqual(packet.retrieval_status, 'supported')
                    self.assertIsNone(packet.abstention_reason)
                    self.assertEqual(packet.truncation_reasons, ('result_limit',))
                serialized = json.dumps(projected)
                for private in ('Omitted witness body.', 'omitted-source', 'omitted-bridge-label',
                                'vector', '_source', '_seq_no', '_primary_term', 'creation_digest', 'history'):
                    self.assertNotIn(private, serialized)

    def test_oversized_history_refuses_correction_but_active_record_can_be_forgotten(self):
        record = self.remember()
        ident = record['id']
        with patch('palimpsest.opensearch_authority._MAX_HISTORY_BYTES', 10, create=True):
            with self.assertRaisesRegex(ValueError, 'history capacity'):
                self.store.correct(ident, 'Copper Orchid is cleared.', 'test', 1)
        self.assertEqual(self.store.inspect(ident)['revision'], 1)
        self.assertEqual(self.store.forget(ident, 1)['revision'], 2)

    def test_no_sqlite_vector_written_in_same_document_and_reopened(self):
        with patch('sqlite3.connect', side_effect=AssertionError('SQLite must not open')):
            record = self.remember()
            saved = self.backend.documents[record['id']]['_source']
            self.assertEqual(saved['vector'], [1., 0.])
            self.assertEqual(saved['content'], record['content'])
            reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
            reopened.verify()
            self.assertEqual(reopened.inspect(record['id'])['content'], record['content'])
            rows = reopened.search('Copper Orchid', 3)
            self.assertEqual(rows[0]['id'], record['id'])
            self.assertIn('bsc_similarity', rows[0])
            self.assertIn('embedding_score', rows[0])
            self.assertIn('entity_score', rows[0])

    def test_generation_mismatch_precedes_embedding_and_mutation(self):
        for operational in (False, True):
            backend = OpenSearchFixture()
            writer = OpenSearchAuthority(backend, self.provider, 'vm', 'default', operational=operational)
            writer.initialize()
            self.assertEqual(backend.mapping['_meta']['schema'],
                             'palimpsest-authority-v2' if operational else 'palimpsest-authority-v1')
            wrong = OpenSearchAuthority(backend, self.provider, 'vm', 'default', operational=not operational)
            with (patch.object(self.provider, 'embed', side_effect=AssertionError('unexpected embedding')),
                  patch.object(backend, '_request', wraps=backend._request) as requests):
                for action in (wrong.initialize, wrong.retention_preview,
                               lambda wrong=wrong: wrong.remember('Synthetic fixture.', 'test', category='operational')):
                    with self.assertRaisesRegex(ValueError, 'schema, model or scope'):
                        action()
                self.assertTrue(all(call.args[0] == 'GET' for call in requests.call_args_list))
            if operational:
                del backend.mapping['properties']['history']
                with self.assertRaisesRegex(ValueError, 'schema, model or scope'):
                    writer.initialize()
                self.assertNotIn('history', backend.mapping['properties'])
            else:
                with self.assertRaisesRegex(ValueError, 'unsupported authoritative memory category'):
                    writer.remember('Synthetic fixture.', 'test', category='operational')
            self.assertEqual(backend.documents, {})

    def enable_operational(self):
        self.backend = OpenSearchFixture()
        self.store = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default', operational=True)
        self.store.initialize()

    def test_prefetch_filters_each_channel_before_its_candidate_window(self):
        self.enable_operational()
        documents = self.backend.documents
        for number in range(5):
            self.store.remember(f'Copper Orchid canary fixture {number}.', 'canary')
        operational = [self.store.remember(f'Copper Orchid operational fixture {number}.', 'test',
                                           category='operational')['id'] for number in range(3)]
        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default', operational=True)
        self.assertEqual(reopened.inspect(operational[0])['category'], 'operational')
        eligible = self.store.remember('Copper Orchid eligible fixture.', 'test')['id']
        request = self.backend._request
        channels = []

        def bounded(method, path, body=None, **kwargs):
            if not path.startswith('/_search?'):
                return request(method, path, body, **kwargs)
            query = body['query']
            if 'knn' in query:
                vector = query['knn']['vector']
                channels.append('semantic')
                filters = vector['filter']['bool']['filter']
                size = vector['k']
            else:
                channels.append(next(iter(query['bool']['must'][0])))
                filters = query['bool']['filter']
                size = body['size']
            hits = list(documents.values())
            for clause in filters:
                if 'terms' in clause:
                    field, values = next(iter(clause['terms'].items()))
                    hits = [hit for hit in hits if hit['_source'].get(field) in values]
                if 'bool' in clause and 'must_not' in clause['bool']:
                    for exclusion in clause['bool']['must_not']:
                        field, value = next(iter(exclusion['term'].items()))
                        hits = [hit for hit in hits if hit['_source'].get(field) != value]
            hits = hits[:size]
            self.assertNotIn('canary', [hit['_source']['source'] for hit in hits], channels[-1])
            self.assertEqual([hit['_id'] for hit in hits], [eligible] if checking_prefetch else
                             [*operational, eligible], channels[-1])
            return {'timed_out': False, '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                    'hits': {'hits': hits}}

        checking_prefetch = False
        with patch.object(self.backend, '_request', side_effect=bounded):
            ordinary = reopened.search('Copper Orchid', len(operational) + 1)
            self.assertEqual({row['id']: row['category'] for row in ordinary},
                             dict.fromkeys(operational, 'operational') | {eligible: 'general'})
            self.assertEqual(channels, ['match', 'semantic', 'terms'])
            channels.clear()
            checking_prefetch = True
            rows = reopened.search('Copper Orchid', 1, prefetch=True)
        self.assertEqual(channels, ['match', 'semantic', 'terms'])
        self.assertEqual([row['id'] for row in rows], [eligible])
        self.assertEqual((rows[0]['lexical_rank'], rows[0]['semantic_rank'], rows[0]['entity_score']), (1, 1, 1.))
        with self.assertRaisesRegex(ValueError, 'unsupported authoritative memory category'):
            self.store.remember('Copper Orchid unsupported category.', 'test', category='tool')

    def test_recall_refuses_incomplete_semantic_search_after_a_valid_lexical_hit(self):
        ident = self.remember()['id']
        self.assertEqual([row['id'] for row in self.store.search('Copper Orchid')], [ident])
        request = self.backend._request
        shards = {'total': 2, 'successful': 2, 'skipped': 0, 'failed': 0}
        for mutation in ({'_shards': {**shards, 'successful': 1}},
                         {'_shards': {**shards, 'failed': False}},
                         {'_shards': {key: value for key, value in shards.items() if key != 'skipped'}},
                         {'_shards': {**shards, 'skipped': False}},
                         {'_shards': {**shards, 'skipped': -1}},
                         {'_shards': {**shards, 'skipped': 3}},
                         {'_shards': {**shards, 'failures': [{'reason': 'synthetic-shard-error'}]}},
                         {'_shards': {'failed': 0}}, {'terminated_early': True},
                         {'error': 'synthetic-incomplete'}):
            def incomplete(method, path, body=None, *, mutation=mutation, **kwargs):
                result = request(method, path, body, **kwargs)
                if path.startswith('/_search?') and body is not None and 'knn' in body['query']:
                    return {**result, **mutation}
                return result

            with self.subTest(mutation=mutation), patch.object(self.backend, '_request', side_effect=incomplete) as calls:
                with self.assertRaisesRegex(RuntimeError, 'OpenSearch recall was incomplete'):
                    self.store.search('Copper Orchid')
                queries = [entry.args[2]['query'] for entry in calls.call_args_list
                           if entry.args[1].startswith('/_search?')]
                self.assertEqual(len(queries), 2)
                self.assertIn('match', queries[0]['bool']['must'][0])
                self.assertIn('knn', queries[1])
                self.assertFalse(any(entry.args[1].startswith('/_mget') for entry in calls.call_args_list))

        def with_can_match_skip(method, path, body=None, **kwargs):
            result = request(method, path, body, **kwargs)
            if path.startswith('/_search?'):
                return {**result, '_shards': {**shards, 'skipped': 1}}
            return result

        with patch.object(self.backend, '_request', side_effect=with_can_match_skip):
            self.assertEqual([row['id'] for row in self.store.search('Copper Orchid')], [ident])

    def test_prefetch_rechecks_each_fresh_readback_even_with_matching_cas(self):
        self.enable_operational()
        record = self.remember()
        request = self.backend._request
        for field, value in [('source', 'canary'), ('category', 'operational')]:
            for query, final_only in [('Copper Orchid', False), ('Copper Orchid ' * 100, True)]:
                with self.subTest(field=field, final_only=final_only):
                    reads = []

                    def changed_readback(method, path, body=None, *, reads=reads,
                                         final_only=final_only, field=field, value=value, **kwargs):
                        response = request(method, path, body, **kwargs)
                        if path.startswith('/_mget?'):
                            reads.append(body['ids'])
                            if not final_only or len(reads) == 3:
                                response['docs'][0]['_source'][field] = value
                        return response

                    with patch.object(self.backend, '_request', side_effect=changed_readback):
                        self.assertEqual(self.store.search(query, 1, prefetch=True), [])
                    self.assertEqual(reads, [[record['id']]] * (3 if final_only else 1))

    def test_query_wrapper_normalizes_current_channels_only_for_exact_prefix(self):
        self.store.remember('Copper Orchid is a test project.', 'test', t_valid='2025-12-31T00:00:00Z')
        tail = 'Orchid\tproject?  '
        for starter in ('who', 'whom', 'whose', 'which', 'what', 'where', 'when', 'why', 'how'):
            remainder = f'{starter.upper()}\t{tail}'
            with self.subTest(starter=starter):
                with patch.object(self.provider, 'embed', wraps=self.provider.embed) as embed, \
                        patch.object(self.store, '_hits', wraps=self.store._hits) as hits, \
                        patch('palimpsest.opensearch_authority._now', return_value='2026-01-01T00:00:00+00:00'):
                    expected = self.store.search(remainder)
                    self.assertTrue(expected)
                    expected_hits = hits.call_args_list[:]
                    hits.reset_mock()
                    embed.reset_mock()
                    self.assertEqual(self.store.search(f'cAN\tYoU  tElL\tMe \t{remainder}'), expected)
                embed.assert_called_once_with([remainder])
                self.assertEqual(hits.call_args_list, expected_hits)

        for query in (' Can you tell me who Orchid project', 'Can\nyou tell me who Orchid project',
                      'Can you tell me\u00a0who Orchid project', 'Can you tell me who\nOrchid project',
                      'Can you tell me who\u00a0Orchid project', 'Can you tell me whOsever Orchid project',
                      'Can you tell me whİch Orchid project', 'Can you tell me who?',
                      'Can you tell me who', 'Can you tell me about Orchid project',
                      'Can you tell me Can you tell me who Orchid project'):
            with self.subTest(query=query), patch.object(self.provider, 'embed', wraps=self.provider.embed) as embed:
                self.store.search(query)
                embed.assert_called_once_with([query])

    def test_exact_verb_inflection_does_not_admit_related_nouns_or_missing_predicates(self):
        self.store.remember('The Cedar probe entrance is marked on the left edge.', 'test')
        query = 'From which edge does the Cedar probe enter?'
        self.assertEqual(self.store.search(query), [])
        fact = self.store.remember('The Cedar probe enters from the left edge.', 'test')
        self.assertEqual([row['id'] for row in self.store.search(query)], [fact['id']])
        self.assertEqual(self.store.search('How high above the deck does the Cedar probe enter?'), [])

    def test_current_record_is_not_proof_of_current_approval(self):
        self.store.remember('The formerly approved valve for Cedar pump was V-3.', 'test')
        query = 'Which valve is currently approved for Cedar pump?'
        self.assertEqual(self.store.search(query), [])
        current = self.store.remember('The currently approved valve for Cedar pump is V-7.', 'test')
        self.assertEqual([row['id'] for row in self.store.search(query)], [current['id']])

    def test_query_wrapper_is_removed_before_chunking_but_never_per_chunk(self):
        self.store.remember('You can find the Orchid project here.', 'test')
        first = 'Who ' + ('Orchid ' * 139).rstrip()
        second = 'Can you tell me where Orchid project Orchid project Orchid'
        query = f'{first}\n{second}'
        expected = self.store.search(query)
        self.assertTrue(expected)
        with patch.object(self.provider, 'embed', wraps=self.provider.embed) as embed, \
                patch.object(self.store, '_full_query_supported', wraps=self.store._full_query_supported) as support:
            self.assertEqual(self.store.search(f'Can you tell me {query}'), expected)
        self.assertEqual([call.args[0][0] for call in embed.call_args_list], [first, second])
        support.assert_called_once_with(query, expected[0]['content'])

    def test_query_wrapper_does_not_bypass_raw_size_validation(self):
        query = 'Can you tell me who ' + 'x' * 4090
        with patch.object(self.backend, '_request', wraps=self.backend._request) as request:
            with self.assertRaisesRegex(ValueError, 'invalid query'):
                self.store.search(query)
        request.assert_not_called()

    def test_query_at_chunk_budget_uses_single_direct_search(self):
        record = self.remember()
        query = 'Copper Orchid is a test project.' + ' ' * 992
        self.assertEqual(len(query), 1024)
        with patch.object(self.provider, 'embed', wraps=self.provider.embed) as embed:
            rows = self.store.search(query, 3)
        self.assertEqual([call.args[0][0] for call in embed.call_args_list], [query])
        self.assertEqual([row['id'] for row in rows], [record['id']])
        self.assertEqual(rows[0]['retrieval_method'], 'opensearch-lexical+vector+bsc+entity-v1')

    def test_long_query_searches_middle_and_deduplicates_fused_results(self):
        record = self.remember()
        query = ('project ' * 150 + '\nCopper Orchid.\n' + 'project ' * 150).strip()
        with patch.object(self.provider, 'embed', wraps=self.provider.embed) as embed:
            rows = self.store.search(query, 3)
        chunks = [call.args[0][0] for call in embed.call_args_list]
        self.assertGreater(len(chunks), 1)
        self.assertLessEqual(len(chunks), 5)
        self.assertTrue(all(len(chunk) <= 1024 for chunk in chunks))
        self.assertEqual(' '.join(' '.join(chunks).split()), ' '.join(query.split()))
        self.assertTrue(any('Copper Orchid.' in chunk for chunk in chunks))
        self.assertEqual([row['id'] for row in rows], [record['id']])
        self.assertEqual(rows[0]['retrieval_method'], 'opensearch-lexical+vector+bsc+entity-v1')

    def test_chunk_merge_revalidates_memory_forgotten_after_early_chunk(self):
        ident = self.remember()['id']
        handle = self.backend._request
        searches = 0

        def request(method, path, body=None, **kwargs):
            nonlocal searches
            if path.startswith('/_search'):
                searches += 1
                if searches == 4:
                    self.backend.stale = [copy.deepcopy(self.backend.documents[ident])]
                    self.store.forget(ident, 1)
            return handle(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=request):
            self.assertEqual(self.store.search('Copper Orchid ' + 'context ' * 160, 3), [])
        self.assertGreaterEqual(searches, 4)

    def test_chunked_search_fails_closed_without_keyword_fallback(self):
        self.remember()
        self.provider.failed = True
        with self.assertRaises(RuntimeError):
            self.store.search('Copper Orchid ' + 'context ' * 160, 3)

    def test_chunked_search_readback_error_fails_closed(self):
        self.remember()
        handle = self.backend._request

        def request(method, path, body=None, **kwargs):
            if path.startswith('/_mget'):
                return {'docs': [{'_id': next(iter(self.backend.documents)), 'error': {'type': 'stub'}}]}
            return handle(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=request):
            with self.assertRaisesRegex(RuntimeError, 'recall readback'):
                self.store.search('Copper Orchid ' + 'context ' * 160, 3)

    def test_oversized_total_query_is_rejected_without_backend_work(self):
        with patch.object(self.provider, 'embed', wraps=self.provider.embed) as embed:
            with self.assertRaises(ValueError):
                self.store.search('x' * 4097)
        embed.assert_not_called()

    def test_full_query_budget_stays_within_five_embeds(self):
        query = ('x' * 819 + '\n') * 4 + 'y' * 816
        self.assertEqual(len(query), 4096)
        with patch.object(self.provider, 'embed', wraps=self.provider.embed) as embed:
            self.assertEqual(self.store.search(query), [])
        chunks = [call.args[0][0] for call in embed.call_args_list]
        self.assertEqual(len(chunks), 5)
        self.assertEqual(''.join(chunks), query.replace('\n', ''))

    def test_failed_embedding_does_not_commit(self):
        self.provider.failed = True
        with self.assertRaises(RuntimeError):
            self.remember()
        self.assertEqual(self.backend.documents, {})

    def test_write_replay_and_stale_revision_conflict(self):
        original = self.remember()
        self.assertEqual(self.remember()['id'], original['id'])
        with self.assertRaises(ValueError):
            self.store.remember('Other content', 'test', request_id='create-1')
        corrected = self.store.correct(original['id'], 'Silver Orchid is the new project.', 'test', 1)
        self.assertEqual(corrected['revision'], 2)
        with self.assertRaises(WriteConflict):
            self.store.correct(original['id'], 'Wrong', 'test', 1)

    def test_derived_materialization_revives_only_withdrawn_records(self):
        first = self.store.remember_derived('Copper Orchid derived', 'document:MEMORY.md',
                                            'general', 'derived-1')
        self.assertEqual(first['status'], 'active')
        self.assertEqual(self.store.remember_derived('Copper Orchid derived', 'document:MEMORY.md',
                                                     'general', 'derived-1')['id'], first['id'])
        self.assertEqual(self.store.withdraw_request('derived-1')['status'], 'withdrawn')
        self.assertEqual(self.store.search('Copper Orchid derived'), [])
        revived = self.store.remember_derived('Copper Orchid derived', 'document:MEMORY.md',
                                              'general', 'derived-1')
        self.assertEqual((revived['id'], revived['revision']), (first['id'], 3))
        self.assertEqual([row['content'] for row in self.store.search('Copper Orchid derived')],
                         ['Copper Orchid derived'])
        with self.assertRaisesRegex(ValueError, 'already bound'):
            self.store.remember_derived('Copper Orchid different', 'document:MEMORY.md',
                                        'general', 'derived-1')

    def test_remember_refuses_a_contradictory_document_miss_before_create(self):
        request = self.backend._request
        for extra in ({'_source': None}, {'fields': {}}, {'error': {'type': 'index_not_found_exception'}}):
            def contradictory(method, path, body=None, *, extra=extra, **kwargs):
                result = request(method, path, body, **kwargs)
                if method == 'GET' and path.startswith('/_doc/') and result.get('found') is False:
                    return {**result, **extra}
                return result

            with self.subTest(extra=extra), patch.object(self.backend, '_request', side_effect=contradictory) as requests, \
                 patch.object(self.store, '_write', side_effect=AssertionError('unexpected create')) as write:
                with self.assertRaisesRegex(RuntimeError, 'invalid OpenSearch authority readback'):
                    self.remember()
                write.assert_not_called()
                self.assertFalse(any(record.args[0] == 'PUT' for record in requests.call_args_list))
                self.assertEqual(self.backend.documents, {})

    def test_stale_search_hit_cannot_resurrect_deleted_memory(self):
        ident = self.remember()['id']
        self.backend.stale = [copy.deepcopy(self.backend.documents[ident])]
        self.store.forget(ident, 1)
        self.assertFalse(self.store.search('Copper Orchid', 3))
        with self.assertRaises(ValueError):
            self.store.inspect(ident)
        self.assertNotIn('vector', self.backend.documents[ident]['_source'])
        self.assertNotIn('content', self.backend.documents[ident]['_source'])
        with self.assertRaises(ValueError):
            self.remember()

    def test_expiry_is_scoped_and_excludes_browse_search_and_temporal_recall(self):
        record = self.store.remember('Copper Orchid project charter', 'test',
                                     request_id='expiry-create', t_valid='2026-01-01T00:00:00Z')
        expiring = self.store.set_retention(
            record['id'], '2026-01-02T00:00:00Z', expected_revision=1)
        self.assertEqual(expiring['expires_at'], '2026-01-02T00:00:00Z')
        with patch('palimpsest.opensearch_authority._now', return_value='2026-01-03T00:00:00+00:00'):
            self.assertEqual(self.store.search('Copper Orchid'), [])
            self.assertEqual(self.store.browse()['results'], [])
            self.assertEqual(self.store.search('Copper Orchid', as_of='2026-01-01T12:00:00Z'), [])
        with self.assertRaisesRegex(ValueError, 'already bound|expired'):
            self.store.remember('Copper Orchid project charter', 'test', request_id='expiry-create',
                                t_valid='2026-01-01T00:00:00Z')

    def test_operational_lifecycle_and_retention_reject_v1_handle(self):
        self.enable_operational()
        old = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        ident = self.store.remember('Copper Orchid operational fixture.', 'test', category='operational',
                                   t_valid='2026-01-01T00:00:00Z')['id']
        self.store.correct(ident, 'Copper Orchid revised fixture.', 'test', 1,
                           t_valid='2026-01-02T00:00:00Z')
        row = self.store.inspect(ident)
        self.assertEqual(row['category'], 'operational')
        self.assertEqual([item['category'] for item in row['history']], ['operational'])
        self.store.set_retention(ident, '2026-01-03T00:00:00Z', expected_revision=2)
        preview = self.store.retention_preview('2026-01-04T00:00:00Z')
        self.assertEqual(preview['counts']['eligible'], 1)
        args = (preview['now'], preview['policy_version'], preview['preview_hash'], True, 'ops-expire')
        with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
            for action in (lambda: old.inspect(ident), lambda: old.forget(ident, 3),
                           lambda: old.retention_execute(*args)):
                with self.assertRaisesRegex(ValueError, 'schema, model or scope'):
                    action()
            self.assertTrue(all(call.args[0] == 'GET' for call in requests.call_args_list))
        result = self.store.retention_execute(*args)
        self.assertEqual(result['counts']['tombstoned'], 1)
        tombstone = self.backend.documents[ident]['_source']
        self.assertEqual(tombstone['state'], 'expired')
        self.assertTrue({'content', 'category', 'history', 'temporal_history', 'vector'}.isdisjoint(tombstone))
        self.assertEqual(self.store.retention_execute(*args), result)

    def test_current_and_history_categories_are_validated_for_each_generation(self):
        for operational in (False, True):
            backend = OpenSearchFixture()
            store = OpenSearchAuthority(backend, self.provider, 'vm', 'default', operational=operational)
            store.initialize()
            ident = store.remember('Copper Orchid fixture.', 'test')['id']
            store.correct(ident, 'Copper Orchid revision.', 'test', 1)
            row = backend.documents[ident]['_source']
            for target in (row, row['history'][0]):
                for invalid in ('tool', []) if operational else ('operational', 'tool', []):
                    with self.subTest(operational=operational, historical=target is not row, category=invalid):
                        with patch.dict(target, category=invalid):
                            with self.assertRaisesRegex(RuntimeError, 'invalid OpenSearch authority readback'):
                                store.inspect(ident)

    def test_retention_preview_is_bounded_and_apply_uses_revision_guarded_tombstones(self):
        expired = self.store.remember('Copper Orchid record', 'test')['id']
        self.store.set_retention(expired, '2026-01-01T00:00:00Z', expected_revision=1)
        preview = self.store.retention_preview('2026-01-02T00:00:00Z')
        self.assertEqual(preview['counts']['eligible'], 1)
        self.assertNotIn('content', repr(preview))
        result = self.store.retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True, 'expire-batch')
        self.assertEqual(result['counts']['tombstoned'], 1)
        self.assertEqual(self.backend.documents[expired]['_source']['state'], 'expired')
        self.assertNotIn('content', self.backend.documents[expired]['_source'])
        self.assertEqual(self.store.retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True, 'expire-batch'), result)

    def test_retention_retry_refuses_different_preview_and_reports_partial_apply(self):
        for n in range(2):
            ident = self.store.remember(f'Copper Orchid retention {n}', 'test')['id']
            self.store.set_retention(ident, '2026-01-01T00:00:00Z', expected_revision=1)
        preview = self.store.retention_preview('2026-01-02T00:00:00Z')
        args = (preview['now'], preview['policy_version'], preview['preview_hash'], True, 'partial-apply')
        actual_write = self.store._write
        writes = 0

        def fail_after_first(*args, **kwargs):
            nonlocal writes
            writes += 1
            if writes == 2:
                raise RuntimeError('transport interrupted')
            return actual_write(*args, **kwargs)

        with patch.object(self.store, '_write', side_effect=fail_after_first):
            with self.assertRaisesRegex(RuntimeError, 'transport interrupted'):
                self.store.retention_execute(*args)
        self.assertEqual(self.store.retention_execute(*args)['status'], 'partial')
        with self.assertRaisesRegex(ValueError, 'already bound'):
            self.store.retention_execute(args[0], args[1], '0' * 64, True, args[4])

    def test_retention_preview_cannot_authorize_writes_after_authority_replacement(self):
        ident = self.store.remember('Synthetic expiry confirmation fixture', 'test')['id']
        self.store.set_retention(ident, '2099-01-01T00:00:00Z', expected_revision=1)
        preview = self.store.retention_preview('2099-01-02T00:00:00Z')
        state = copy.deepcopy(self.backend.documents)
        # A restored index can have the same logical rows and CAS values. A
        # new client pins the new UUID, so its ordinary verify will succeed.
        other = copy.deepcopy(self.backend)
        other.index_uuid = 'replacement-authority'
        reopened = OpenSearchAuthority(other, self.provider, 'vm', 'default')
        reopened.verify()

        def execute(authority, confirmed):
            return authority.retention_execute(confirmed['now'], confirmed['policy_version'],
                                               confirmed['preview_hash'], True, 'authority-bound-apply')

        with patch.object(other, '_request', wraps=other._request) as requests:
            with self.assertRaisesRegex(ValueError, 'preview changed'):
                execute(reopened, preview)
            self.assertFalse(any(call.args[0] == 'PUT' for call in requests.call_args_list))
        self.assertEqual(other.documents, state)
        self.assertEqual(self.backend.documents, state)
        fresh = reopened.retention_preview(preview['now'])
        self.assertEqual(fresh['items'], preview['items'])
        self.assertNotEqual(fresh['preview_hash'], preview['preview_hash'])
        result = execute(reopened, fresh)
        self.assertEqual(result['counts'], {'tombstoned': 1})
        self.assertEqual(execute(reopened, fresh), result)

    def test_retention_apply_detects_concurrent_revision_change(self):
        ident = self.store.remember('Copper Orchid record', 'test')['id']
        self.store.set_retention(ident, '2026-01-01T00:00:00Z', expected_revision=1)
        preview = self.store.retention_preview('2026-01-02T00:00:00Z')
        self.store.correct(ident, 'Silver Orchid record', 'test', 2)
        with self.assertRaisesRegex(ValueError, 'preview changed'):
            self.store.retention_execute(preview['now'], preview['policy_version'],
                                         preview['preview_hash'], True, 'expire-race')

    def test_scope_and_legacy_mapping_rejected(self):
        with self.assertRaises(ValueError):
            OpenSearchAuthority(self.backend, self.provider, 'other', 'default').verify()
        self.backend.mapping = {'properties': {'vector': {'type': 'knn_vector'}}}
        with self.assertRaises(ValueError):
            self.store.initialize()

    def test_initialize_upgrades_legacy_mapping_for_history(self):
        legacy = copy.deepcopy(self.backend.mapping)
        for field in ('history', 'expires_at', 'retention_request_id'):
            legacy['properties'].pop(field, None)
        self.backend.mapping = legacy

        self.store.initialize()

        self.assertEqual(self.backend.mapping['properties']['history'],
                         {'type': 'object', 'enabled': False})

    def test_correction_retains_readable_prior_revisions(self):
        original = self.remember()
        self.store.correct(original['id'], 'Silver Orchid is the new project.', 'reviewed', 1)

        inspected = self.store.inspect(original['id'])

        self.assertEqual(inspected['content'], 'Silver Orchid is the new project.')
        self.assertEqual(inspected['revision'], 2)
        self.assertEqual(inspected['history'], [
            {'revision': 1, 'content': 'Copper Orchid is a test project.', 'source': 'test',
             'category': 'general', 'updated_at': original['updated_at']}
        ])

    def test_forget_erases_current_and_retained_revision_content(self):
        original = self.remember()
        self.store.correct(original['id'], 'Silver Orchid is the new project.', 'reviewed', 1)

        self.store.forget(original['id'], 2)

        stored = self.backend.documents[original['id']]['_source']
        self.assertEqual(stored['state'], 'forgotten')
        self.assertNotIn('content', stored)
        self.assertNotIn('history', stored)
        self.assertNotIn('Copper Orchid is a test project.', repr(stored))
        self.assertNotIn('Silver Orchid is the new project.', repr(stored))

    def test_correction_and_forget_racing_on_same_revision_cannot_both_commit(self):
        original = self.remember()
        current = self.store._at_revision(original['id'], 1)
        corrected = self.store._active('Silver Orchid is the new project.', 'reviewed',
                                       'general', 2, current['_source']['creation_digest'])
        forgotten = {**self.store.scope, 'state': 'forgotten', 'revision': 2,
                     'updated_at': '2026-01-01T00:00:00+00:00'}

        self.store._write(original['id'], corrected, current)
        with self.assertRaises(WriteConflict):
            self.store._write(original['id'], forgotten, current)
        self.assertEqual(self.store.inspect(original['id'])['content'], corrected['content'])

    def test_separate_vector_backend_refused(self):
        with self.assertRaisesRegex(ValueError, 'separate vector backend'):
            OpenSearchAuthority.from_environment({'PALIMPSEST_NATIVE_VECTOR_BACKEND': 'sqlite3'}, 'vm', 'default')

    def test_replaced_index_is_not_served(self):
        original = self.remember()
        self.backend.index_uuid = 'recreated-index'
        with self.assertRaisesRegex(RuntimeError, 'index or cluster changed'):
            self.store.inspect(original['id'])

    def test_library_paginates_and_omits_forgotten_records(self):
        first = self.remember()
        second = self.store.remember('Second memory', 'test')
        third = self.store.remember('Third memory', 'test')
        self.store.forget(second['id'], 1)
        page = self.store.browse(1)
        self.assertEqual([r['id'] for r in page['results']], [third['id']])
        self.assertEqual(page['next_offset'], 1)
        tail = self.store.browse(1, 1)
        self.assertEqual([r['id'] for r in tail['results']], [first['id']])
        self.assertIsNone(tail['next_offset'])

    def test_bad_record_does_not_break_other_recall(self):
        valid = self.remember()
        other = self.store.remember('Another Orchid', 'test')
        del self.backend.documents[other['id']]['_source']['source']
        self.assertEqual([r['id'] for r in self.store.search('Copper Orchid', 4)], [valid['id']])

    def test_remote_credentials_embedding_tls_and_typo_required(self):
        prefix = 'PALIMPSEST_OPENSEARCH_AUTHORITY_'
        base = {prefix + 'URL': 'https://example.test', prefix + 'INDEX': 'test-index',
                prefix + 'DIMENSION': '2', prefix + 'ALLOW_REMOTE': 'true',
                'REMOTE_GPU_EMBEDDING_URL': 'http://127.0.0.1:11434/v1', 'REMOTE_GPU_EMBEDDING_MODEL': 'test'}
        with self.assertRaisesRegex(ValueError, 'authenticated credentials'):
            OpenSearchAuthority.from_environment(base, 'vm', 'default')
        base[prefix + 'MAINTENANCE_READ_TOKEN'] = 'm' * 40
        base[prefix + 'MAINTENANCE_WRITE_TOKEN'] = 'w' * 40
        base[prefix + 'API_KEY'] = 'test-placeholder'
        base['REMOTE_GPU_EMBEDDING_URL'] = 'http://example.test/v1'
        with self.assertRaisesRegex(ValueError, 'embedding requests require TLS'):
            OpenSearchAuthority.from_environment(base, 'vm', 'default')
        base[prefix + 'DIMENSIONS'] = '2'
        with self.assertRaisesRegex(ValueError, 'unknown.*setting'):
            OpenSearchAuthority.from_environment(base, 'vm', 'default')
