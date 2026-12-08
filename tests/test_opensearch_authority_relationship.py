"""Offline authority binding for the synthetic relationship fixture."""
import copy
import unittest
from collections.abc import Callable
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
from tests.test_opensearch_relationship import NAMESPACE, QUERY, TEXTS, WORKSPACE

_NOW = '2026-11-01T00:00:00Z'
_VALID_FROM = '2026-01-02T00:00:00Z'


class RelationshipAuthorityFixture(OpenSearchFixture):
    def __init__(self):
        super().__init__()
        self.reads = []
        self.searches = []
        self.before_readback: Callable[[int], None] | None = None

    def _request(self, method, path, body=None, **kwargs):
        if path.startswith('/_search?'):
            self.searches.append((path, copy.deepcopy(body)))
        if path.startswith('/_mget?'):
            assert body is not None
            self.reads.append((path, tuple(body['ids'])))
            if self.before_readback is not None:
                self.before_readback(len(self.reads))
        return super()._request(method, path, body, **kwargs)


class OpenSearchAuthorityRelationshipTests(unittest.TestCase):
    def setUp(self):
        clock = patch('palimpsest.opensearch_authority._now', return_value=_NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.backend = RelationshipAuthorityFixture()
        self.provider = Embeddings()
        self.authority = OpenSearchAuthority(self.backend, self.provider, NAMESPACE, WORKSPACE)
        self.authority.initialize()
        self.ids = tuple(self.authority.remember(text, 'evaluation:fixture', t_valid=_VALID_FROM)['id']
                         for text in TEXTS)

    def recall(self, **kwargs):
        with (patch.object(self.provider, 'embed', side_effect=AssertionError('unexpected query embedding')),
              patch('palimpsest.opensearch_authority.score_candidates', side_effect=AssertionError('ranking fallback')),
              patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback'))):
            return self.authority._search_relationships(QUERY, policy={}, **kwargs)

    def test_private_recall_admits_full_chain_without_changing_default_recall(self):
        self.assertEqual(self.authority.search(QUERY), [])
        self.backend.searches.clear()
        self.backend.reads.clear()

        result = self.recall(prefetch=True)
        self.assertEqual(result.result_ids, self.ids)
        chain, = result.chains
        self.assertEqual(chain.witness_ids, self.ids)
        self.assertEqual(chain.bridges, ('mira', 'platform'))
        self.assertEqual(chain.supported_clauses, (0,))
        self.assertEqual(result.truncation_reasons, ())
        (path, body), = self.backend.searches
        self.assertEqual(path, '/_search?allow_partial_search_results=false')
        self.assertFalse(body['_source'])
        self.assertTrue(body['seq_no_primary_term'])
        self.assertLessEqual(body['size'], 26)
        filters = body['query']['bool']['filter']
        for field, value in {**self.authority.scope, 'model': self.authority.model, 'state': 'active'}.items():
            self.assertIn({'term': {field: value}}, filters)
        self.assertIn({'bool': {'must_not': [{'term': {'source': 'canary'}}]}}, filters)
        self.assertIn({'terms': {'category': ['fact', 'general', 'preference', 'procedure', 'user_pref']}}, filters)
        self.assertIn({'range': {'valid_from': {'lte': _NOW}}}, filters)
        for field in ('valid_to', 'expires_at'):
            self.assertIn({'bool': {'should': [
                {'bool': {'must_not': [{'exists': {'field': field}}]}},
                {'range': {field: {'gte': _NOW}}},
            ], 'minimum_should_match': 1}}, filters)
        self.assertEqual(len(self.backend.reads), 2)
        for path, ids in self.backend.reads:
            self.assertIn('realtime=true', path)
            self.assertEqual(set(ids), set(self.ids))

    def test_stale_intermediate_refuses_chain_even_when_not_a_result_id(self):
        positive = self.recall(limit=1)
        self.assertEqual(positive.result_ids, self.ids[:1])
        self.assertEqual(positive.chains[0].witness_ids, self.ids)
        middle = self.backend.documents[self.ids[1]]
        for token in ('_seq_no', '_primary_term'):
            with self.subTest(token=token), patch.dict(middle):
                self.backend.reads.clear()

                def advance_version(read_number, version_token=token):
                    if read_number == 2:
                        middle[version_token] += 1

                self.backend.before_readback = advance_version
                result = self.recall(limit=1)
                self.assertEqual(len(self.backend.reads), 2)
                self.assertEqual(self.backend.reads[-1][1], self.ids)
                self.assertEqual(result.result_ids, ())
                self.assertEqual(result.chains, ())
                self.assertIn('witness_revalidation', result.truncation_reasons)

    def test_final_readback_rechecks_deadlines_after_network_wait(self):
        deadline = '2026-11-01T00:00:01Z'
        source = self.backend.documents[self.ids[1]]['_source']
        for field in ('expires_at', 'valid_to'):
            with self.subTest(field=field), patch.dict(source, {field: deadline}):
                self.backend.reads.clear()
                clock = [_NOW]

                def cross_deadline(read_number, reading=clock):
                    if read_number == 2:
                        reading[0] = deadline

                self.backend.before_readback = cross_deadline
                with patch('palimpsest.opensearch_authority._now', side_effect=lambda reading=clock: reading[0]):
                    result = self.recall(limit=1)
                self.assertEqual(len(self.backend.reads), 2)
                self.assertEqual(result.result_ids, ())
                self.assertEqual(result.chains, ())
                self.assertIn('witness_revalidation', result.truncation_reasons)

    def test_identity_recheck_precedes_final_witness_readback(self):
        middle = self.backend.documents[self.ids[1]]
        verify = self.authority.verify
        checks = []

        def change_during_second_identity_check():
            proof = verify()
            checks.append(len(self.backend.reads))
            if len(checks) == 2:
                middle['_seq_no'] += 1
            return proof

        with patch.object(self.authority, 'verify', side_effect=change_during_second_identity_check):
            result = self.recall(limit=1)
        self.assertEqual(len(checks), 2)
        self.assertEqual(len(self.backend.reads), 2)
        self.assertEqual(result.result_ids, ())
        self.assertEqual(result.chains, ())
        self.assertIn('witness_revalidation', result.truncation_reasons)
        self.assertEqual(checks, [0, 1])

    def test_candidate_overflow_refuses_bridge_without_reading_past_cap(self):
        for number in range(23):
            self.authority.remember(f'Unrelated record {number}', 'evaluation:fixture', t_valid=_VALID_FROM)

        result = self.recall()
        self.assertEqual(result.result_ids, ())
        self.assertEqual(result.chains, ())
        self.assertIn('candidate_limit', result.truncation_reasons)
        (_, body), = self.backend.searches
        self.assertEqual(body['size'], 26)
        (_, ids), = self.backend.reads
        self.assertEqual(len(ids), 25)
        self.assertTrue(set(self.ids).issubset(ids))

    def test_index_hit_must_match_first_realtime_readback(self):
        self.backend.stale = copy.deepcopy(list(self.backend.documents.values()))
        self.backend.documents[self.ids[1]]['_seq_no'] += 1

        result = self.recall()
        self.assertEqual(result.result_ids, ())
        self.assertEqual(result.chains, ())
        self.assertIn('candidate_limit', result.truncation_reasons)
        self.assertEqual(len(self.backend.reads), 1)
