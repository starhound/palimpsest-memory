"""Real Service side effects and explicit scoped metadata lifecycle, offline."""
import hashlib
import json
import unittest
import uuid
from pathlib import Path

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests import test_query_support


class AttributionPrivacyTests(unittest.TestCase):
    service: Service
    store: Store
    principal: Identity
    setUp = test_query_support.QuerySupportTests.setUp

    def remember(self, text='Cedar budget'):
        row = self.store.remember(text, 'synthetic', t_valid='2000-01-01T00:00:00Z')
        self.store.provenance_repair(row['id'], user_confirmed=True, source_ref='synthetic evidence')
        return row

    def retrieve(self, **args):
        return self.service.dispatch('retrieval_attribution', {'query': 'Cedar budget', **args},
                                     principal=self.principal)

    def rows(self):
        with self.store._connection() as db:
            return [dict(r) for r in db.execute('SELECT * FROM attribution_events')]

    def test_query_hash_key_scope_and_durable_replay(self):
        fact = self.remember()
        first = self.retrieve()['attributions'][0]['attribution']['id']
        payload = self.rows()[0]['query']
        meta = json.loads(payload)
        self.assertNotIn('Cedar budget', payload)
        self.assertNotIn(hashlib.sha256(b'Cedar budget').hexdigest(), payload)
        self.assertEqual(meta['retention_policy'], 'explicit-scoped-purge-v1')
        other = self.service.dispatch('retrieval_attribution', {'query': 'Cedar budget'},
                                     principal=Identity('other', 'deploy', 'w'))
        self.assertNotEqual(first, other['attributions'][0]['attribution']['id'])
        self.assertNotEqual(self.rows()[0]['query'], self.rows()[1]['query'])
        self.service = Service(Store(self.store._path, namespace='n', workspace='w'), require_principal=True)
        self.assertEqual(first, self.retrieve()['attributions'][0]['attribution']['id'])
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual({r['memory_id'] for r in self.rows()}, {fact['id']})

    def test_historical_selectors_bind_distinct_receipts_and_normalize_offsets(self):
        fact = self.remember()
        current = self.retrieve()['attributions'][0]['attribution']
        before = self.rows()[0]
        expected = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                 json.loads(before['query'])['query_hash'] + '/' + fact['id'] + '/supplied'))
        self.assertEqual(current['id'], expected)
        self.assertNotIn('as_of', json.loads(before['query']))
        selectors = ('2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z')
        with self.assertRaisesRegex(ValueError, 'replay conflict'):
            self.retrieve(attribution_id=current['id'], as_of=selectors[0])
        historical = [self.retrieve(as_of=s)['attributions'][0]['attribution'] for s in selectors]
        self.assertEqual({r['memory_id'] for r in historical}, {fact['id']})
        self.assertEqual(len({current['id'], *(r['id'] for r in historical)}), 3)
        rows = {r['id']: r for r in self.rows()}
        for receipt, selector in zip(historical, selectors, strict=True):
            self.assertEqual(receipt['as_of'], selector)
            self.assertEqual(json.loads(rows[receipt['id']]['query'])['as_of'], selector)
        self.service = Service(Store(self.store._path, namespace='n', workspace='w'), require_principal=True)
        self.assertEqual(self.retrieve(as_of='2025-12-31T19:00:00-05:00')['attributions'][0]['attribution'],
                         historical[0])
        self.assertEqual(self.retrieve()['attributions'][0]['attribution'], current)
        self.assertEqual({r['id']: r for r in self.rows()}, rows)
        self.assertEqual(rows[current['id']], before)

    def test_historical_attribution_admits_the_applicable_superseded_fact(self):
        previous = self.remember('Cedar budget uses copper tokens')
        boundary = '2024-01-15T00:00:00.000200Z'
        successor = self.store.correct(previous['id'], 'Cedar budget uses maple tokens', 'synthetic',
                                       principal=self.principal, t_valid=boundary)
        selected = '2024-01-15T00:00:00.000100Z'
        with self.subTest(stage='search control'):
            row, = self.store.search('Cedar budget', as_of=selected, principal=self.principal)
            self.assertEqual((row['id'], row['status']), (previous['id'], 'superseded'))
        history = self.retrieve(as_of=selected)
        self.assertFalse(history['abstained'], history)
        old_item, = history['attributions']
        next_item, = self.retrieve(as_of=boundary)['attributions']
        self.assertEqual((old_item['id'], old_item['attribution']['as_of']), (previous['id'], selected))
        self.assertEqual((next_item['id'], next_item['attribution']['as_of']), (successor['id'], boundary))
        self.assertNotEqual(old_item['attribution']['id'], next_item['attribution']['id'])
        self.assertEqual(self.retrieve(as_of='2024-01-14T19:00:00.000100-05:00'), history)
        current, = self.retrieve()['attributions']
        self.assertEqual(current['id'], successor['id'])
        self.store.forget(previous['id'], principal=self.principal)
        withdrawn = self.retrieve(as_of=selected)
        self.assertTrue(withdrawn['abstained'])
        self.assertEqual(withdrawn['attributions'], [])

    def test_invalid_selector_rejected_before_search_for_any_query(self):
        from unittest.mock import patch

        self.remember()
        with patch.object(self.store, 'search', wraps=self.store.search) as search:
            for query in ('Cedar budget', 'quasar thermodynamics'):
                for selector in ('', '2026-02-30T00:00:00Z', '0001-01-01T00:00:00+01:00'):
                    with self.subTest(query=query, selector=selector):
                        with self.assertRaisesRegex(ValueError, 'as_of must be a valid ISO 8601 timestamp'):
                            self.retrieve(query=query, as_of=selector)
            search.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_explicit_id_replay_requires_matching_selector(self):
        self.remember()
        aid = 'historical-review'
        first = self.retrieve(attribution_id=aid, as_of='2026-01-01T00:00:00Z')
        before = self.rows()
        self.assertEqual(self.retrieve(attribution_id=aid, as_of='2025-12-31T19:00:00-05:00'), first)
        for selector in (None, '2026-01-02T00:00:00Z'):
            with self.subTest(selector=selector), self.assertRaisesRegex(ValueError, 'replay conflict'):
                self.retrieve(attribution_id=aid, as_of=selector)
        self.assertEqual(self.rows(), before)

    def test_missing_key_fails_closed_without_new_events(self):
        self.remember()
        self.retrieve()
        before = self.rows()
        Path(self.store._path + '.attribution-key').unlink()
        with self.assertRaisesRegex(ValueError, 'key unavailable'):
            self.retrieve()
        self.assertEqual(self.rows(), before)

    def test_legacy_rows_and_ids_are_never_automatically_rewritten(self):
        fact = self.remember()
        aid = str(uuid.uuid5(uuid.NAMESPACE_URL, 'n/w/Cedar budget/' + fact['id'] + '/supplied'))
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO attribution_events VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (aid, 'n', 'w', fact['id'], 'Cedar budget', 'supplied', None, None,
                        aid + ':supplied', self.store._now()))
        before = self.rows()
        self.service = Service(self.store, require_principal=True)
        self.assertEqual(self.rows(), before)
        # Legacy rows lack actor identity: only trusted principal-less operator
        # replay preserves the old ID. Authenticated replay is tested separately.
        replay = self.service.improvements.retrieval_attribution('Cedar budget')
        self.assertEqual(replay['attributions'][0]['attribution']['id'], aid)
        self.assertEqual(self.rows(), before)
        with self.assertRaisesRegex(ValueError, 'replay conflict'):
            self.service.improvements.retrieval_attribution(
                'Cedar budget', attribution_id=aid, as_of='2026-01-01T00:00:00Z')
        historical = self.service.improvements.retrieval_attribution(
            'Cedar budget', as_of='2026-01-01T00:00:00Z')['attributions'][0]['attribution']
        self.assertNotEqual(historical['id'], aid)
        self.assertEqual([row for row in self.rows() if row['id'] == aid], before)

    def test_explicit_id_conflict_and_feedback_scope(self):
        self.remember()
        aid = self.retrieve(attribution_id='reviewed-id')['attributions'][0]['attribution']['id']
        self.assertEqual(aid, 'reviewed-id')
        other = Identity('other', 'deploy', 'w')
        with self.assertRaisesRegex(ValueError, 'replay conflict'):
            self.service.dispatch('retrieval_attribution', {'query': 'Cedar budget',
                                  'attribution_id': aid}, principal=other)
        second = Store(self.store._path, namespace='n', workspace='other')
        other_service = Service(second)
        for method in ('attribution_feedback', 'usefulness_feedback'):
            with self.assertRaisesRegex(ValueError, 'not found'):
                getattr(other_service.improvements, method)(aid, request_id='foreign')
        self.assertEqual(len(self.rows()), 1)

    def test_explicit_retention_removes_linked_feedback_not_other_scope_or_source(self):
        self.remember()
        aid = self.retrieve()['attributions'][0]['attribution']['id']
        self.service.improvements.attribution_feedback(aid, usefulness=1, request_id='typed')
        self.service.improvements.usefulness_feedback(aid, usefulness=0, request_id='learning')
        self.service.improvements.attribution_feedback(aid, usefulness=1, request_id='typed')
        self.service.improvements.usefulness_feedback(aid, usefulness=0, request_id='learning')
        with self.assertRaisesRegex(ValueError, 'replay conflict'):
            self.service.improvements.attribution_feedback(aid, usefulness=0, request_id='typed')
        with self.assertRaisesRegex(ValueError, 'replay conflict'):
            self.service.improvements.usefulness_feedback(aid, usefulness=1, request_id='learning')
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO attribution_events VALUES(?,?,?,?,?,?,?,?,?,?)',
                       ('other', 'n', 'other', 'other-memory', '{}', 'supplied', None, None,
                        'other:supplied', '2000-01-01T00:00:00Z'))
            source = [tuple(r) for r in db.execute('SELECT * FROM memories')]
        result = self.service.improvements.attribution_purge('9999-01-01T00:00:00Z')
        self.assertEqual(result['removed'], {'attribution_events': 1, 'attribution_feedback': 1,
                         'usefulness_feedback_events': 1, 'learning_events': 1})
        self.assertEqual([r['id'] for r in self.rows()], ['other'])
        with self.store._connection() as db:
            self.assertEqual(source, [tuple(r) for r in db.execute('SELECT * FROM memories')])
        self.assertTrue(all(n == 0 for n in self.service.improvements.attribution_purge(
            '9999-01-01T00:00:00Z')['removed'].values()))
        with self.assertRaises(ValueError):
            self.service.improvements.attribution_feedback(aid, request_id='expired')
