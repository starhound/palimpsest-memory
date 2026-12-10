"""Revision-scoped native retention: suppression, delete and chain verification.

These are offline contract tests over the same in-memory OpenSearch fixture used
by the authority tests. They reproduce the SQLite divergence where a correction
creates a new fact identity with no inherited deadline, and verify that deleting
one retained revision does not widen to the whole record.
"""
import copy
import json
import unittest
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_revision import (
    correction_history,
    select_correction_edge,
    select_retained_revision,
)
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

DOC = 'Copper Orchid first revision'
REVISION_TWO = 'Silver Orchid second revision'
_DEADLINE = '2026-02-05T00:00:00Z'
_AFTER = '2026-02-06T00:00:00Z'
_BEFORE = '2026-02-04T00:00:00Z'
_CORRECTION = '2026-02-01T00:00:00Z'


def _range(value, bounds):
    if value is None:
        return False
    if not isinstance(bounds, dict):
        return True
    if 'lte' in bounds and not value <= bounds['lte']:
        return False
    if 'lt' in bounds and not value < bounds['lt']:
        return False
    if 'gte' in bounds and not value >= bounds['gte']:
        return False
    if 'gt' in bounds and not value > bounds['gt']:
        return False
    return True


class FilteredFixture(OpenSearchFixture):
    """Minimal filter-aware fixture for retention discovery, not a search engine."""

    def _matches(self, source, clause):
        if 'term' in clause:
            field, value = next(iter(clause['term'].items()))
            actual = source.get(field)
            if isinstance(actual, list):
                return value in actual
            return actual == value
        if 'terms' in clause:
            field, values = next(iter(clause['terms'].items()))
            return source.get(field) in values
        if 'range' in clause:
            field, bounds = next(iter(clause['range'].items()))
            if field not in source:
                return False
            value = source[field]
            if isinstance(value, list):
                return any(_range(item, bounds) for item in value)
            return _range(value, bounds)
        if 'exists' in clause:
            field = clause['exists']['field']
            return field in source and source[field] is not None
        if 'bool' in clause:
            inner = clause['bool']
            filters = inner.get('filter', [])
            if not all(self._matches(source, item) for item in filters):
                return False
            if any(self._matches(source, item) for item in inner.get('must_not', [])):
                return False
            if 'should' in inner:
                matches = sum(self._matches(source, item) for item in inner['should'])
                if matches < inner.get('minimum_should_match', 1):
                    return False
            if 'must' in inner and not all(self._matches(source, item) for item in inner['must']):
                return False
            return True
        raise AssertionError(f'unsupported fixture filter: {clause}')

    def _request(self, method, path, body=None, **kwargs):
        route, _, _query = path.partition('?')
        if route == '/_search' and method == 'POST' and body is not None:
            hits = list(self.documents.values())
            query = body.get('query', {})
            filters = []
            if 'bool' in query:
                filters = query['bool'].get('filter', [])
                for clause in query['bool'].get('should', []):
                    if 'knn' in clause:
                        filters = clause['knn']['vector'].get('filter', {}).get('bool', {}).get('filter', [])
                        break
            elif 'knn' in query:
                filters = query['knn']['vector'].get('filter', {}).get('bool', {}).get('filter', [])
            hits = [hit for hit in hits if all(self._matches(hit['_source'], item) for item in filters)]
            sort = body.get('sort')
            if sort:
                field = next(iter(sort[0]))
                if field != '_doc':
                    hits.sort(key=lambda hit: hit['_source'].get(field, ''))
            start = body.get('from', 0)
            hits = hits[start:start + body['size']]
            return {'timed_out': False,
                    '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                    'hits': {'total': {'relation': 'eq', 'value': len(hits)},
                             'hits': copy.deepcopy(hits)}}
        return super()._request(method, path, body, **kwargs)


class RevisionRetentionTests(unittest.TestCase):
    def setUp(self):
        self.backend = FilteredFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'revision-retention', 'workspace')
        self.store.initialize()
        self.ident = self.store.remember(DOC, 'fixture', request_id='revision-create',
                                         t_valid='2026-01-01T00:00:00Z')['id']
        self.store.correct(self.ident, REVISION_TWO, 'fixture', 1, t_valid=_CORRECTION,
                           request_id='revision-correct')

    def _set(self, revision, deadline, policy):
        return self.store.set_revision_retention(
            self.ident, revision, deadline, policy, expected_revision=2)

    def test_correction_does_not_inherit_record_or_revision_retention(self):
        self._set(1, _DEADLINE, 'suppress')
        current = self.backend.documents[self.ident]['_source']
        self.assertIsNone(current['expires_at'])
        self.assertEqual([(item['revision'], item['policy'], item['status'])
                          for item in current['revision_retention']],
                         [(1, 'suppress', 'pending')])

        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            rows = self.store.search('Silver Orchid')
        self.assertEqual([row['revision'] for row in rows], [2])
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            historical = self.store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z')
        self.assertEqual(historical, [])

    def test_per_revision_suppression_excludes_only_that_revision(self):
        self._set(1, _DEADLINE, 'suppress')
        preview = self.store.revision_retention_preview(_AFTER)
        self.assertEqual(preview['items'], [{'id': self.ident, 'revision': 1,
                                             'expires_at': _DEADLINE, 'policy': 'suppress'}])
        self.assertNotIn(DOC, repr(preview))
        result = self.store.revision_retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True,
            'revision-suppress')
        self.assertEqual(result['counts'], {'suppressed': 1, 'deleted': 0, 'expected': 1})
        # Suppression is read-time only: the payload remains for audit/readback.
        self.assertEqual(self.backend.documents[self.ident]['_source']['history'][0]['content'], DOC)
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            self.assertEqual(self.store.search('Silver Orchid')[0]['revision'], 2)
            self.assertEqual(self.store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z'), [])
            self.assertIsNone(self.store._read_temporal_revision(
                self.ident, 1, __import__('hashlib').sha256(DOC.encode()).hexdigest(),
                as_of='2026-01-15T00:00:00Z'))

    def test_per_revision_delete_redacts_one_revision_and_keeps_chain_verifiable(self):
        self._set(1, _DEADLINE, 'delete')
        preview = self.store.revision_retention_preview(_AFTER)
        result = self.store.revision_retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True,
            'revision-delete')
        self.assertEqual(result['counts'], {'suppressed': 0, 'deleted': 1, 'expected': 1})
        stored = self.backend.documents[self.ident]['_source']
        self.assertNotIn(DOC, json.dumps(stored))
        redacted = stored['history'][0]
        self.assertTrue(redacted['redacted'])
        self.assertEqual(redacted['content_sha256'],
                         __import__('hashlib').sha256(DOC.encode()).hexdigest())
        self.assertNotIn('content', redacted)
        temporal = stored['temporal_history'][0]
        self.assertTrue(temporal['redacted'])
        self.assertNotIn('vector', temporal)
        self.assertTrue(stored['correction_events'])
        # The corrected tip still verifies and remains recallable.
        self.store.inspect(self.ident)
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            self.assertEqual(self.store.search('Silver Orchid')[0]['revision'], 2)
            self.assertEqual(self.store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z'), [])

    def test_deleting_current_tip_keeps_earlier_revisions_temporally_recallable(self):
        self._set(2, _DEADLINE, 'delete')
        preview = self.store.revision_retention_preview(_AFTER)
        result = self.store.revision_retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True,
            'revision-delete-tip')
        self.assertEqual(result['counts'], {'suppressed': 0, 'deleted': 1, 'expected': 1})
        stored = self.backend.documents[self.ident]['_source']
        self.assertEqual(stored['state'], 'revision_deleted')
        self.assertNotIn(REVISION_TWO, json.dumps(stored))
        self.assertTrue(stored['content_sha256'])
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            self.assertEqual(self.store.search('Silver Orchid'), [])
            self.assertEqual(self.store.browse()['results'], [])
            historical = self.store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z')
        self.assertEqual([(row['revision'], row['content']) for row in historical], [(1, DOC)])

    def test_delete_refuses_a_chain_it_cannot_verify_and_writes_nothing(self):
        self._set(1, _DEADLINE, 'delete')
        preview = self.store.revision_retention_preview(_AFTER)
        stored = self.backend.documents[self.ident]
        stored['_source']['history'][0]['content_sha256'] = '0' * 64
        stored['_source']['history'][0]['redacted'] = True
        stored['_source']['history'][0].pop('content')
        before = copy.deepcopy(self.backend.documents)
        with self.assertRaisesRegex(RuntimeError, 'invalid OpenSearch authority readback|unverifiable'):
            self.store.revision_retention_execute(
                preview['now'], preview['policy_version'], preview['preview_hash'], True,
                'revision-delete-broken')
        self.assertEqual(self.backend.documents, before)

    def test_revision_execute_is_bounded_idempotent_and_rejects_a_different_plan(self):
        second = self.store.remember('Copper Orchid third record', 'fixture', request_id='revision-extra')['id']
        self.store.set_revision_retention(second, 1, _DEADLINE, 'delete', expected_revision=1)
        self._set(1, _DEADLINE, 'suppress')
        preview = self.store.revision_retention_preview(_AFTER)
        self.assertEqual(len(preview['items']), 2)
        args = (preview['now'], preview['policy_version'], preview['preview_hash'], True,
                'revision-batch')
        result = self.store.revision_retention_execute(*args)
        self.assertEqual(result['counts'], {'suppressed': 1, 'deleted': 1, 'expected': 2})
        self.assertEqual(self.store.revision_retention_execute(*args), result)
        with self.assertRaisesRegex(ValueError, 'already bound'):
            self.store.revision_retention_execute(args[0], args[1], '0' * 64, True, args[4])

    def test_redacted_history_remains_auditable_without_content(self):
        self._set(1, _DEADLINE, 'delete')
        preview = self.store.revision_retention_preview(_AFTER)
        self.store.revision_retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True,
            'revision-delete-audit')
        selected = select_retained_revision(self.store, self.ident, 1)
        self.assertEqual(selected['status'], 'redacted')
        self.assertNotIn('content', selected)
        self.assertEqual(selected['content_sha256'],
                         __import__('hashlib').sha256(DOC.encode()).hexdigest())
        history = correction_history(self.store, self.ident)
        self.assertEqual(history['event_count'], 1)
        self.assertEqual(history['events'][0]['field_diff']['status'], 'unavailable')
        self.assertNotIn(DOC, json.dumps(history))
        edge = select_correction_edge(
            self.store, self.ident, self.backend.documents[self.ident]['_source']['correction_events'][0]['event_id'])
        self.assertEqual((edge['before']['revision'], edge['after']['revision']), (1, 2))

    def test_pre_generation_documents_without_revision_policy_fields_still_read(self):
        record = self.store.remember('Copper Orchid legacy document', 'fixture',
                                     request_id='legacy-policy-fields')
        ident = record['id']
        saved = self.backend.documents[ident]['_source']
        for field in ('revision_retention', 'revision_expiry', 'revision_retention_request'):
            saved.pop(field)
        self.assertTrue(self.store._current(self.backend.documents[ident], ident))
        self.assertEqual(self.store.inspect(ident)['content'], 'Copper Orchid legacy document')
        self.store.set_revision_retention(ident, 1, _DEADLINE, 'suppress', expected_revision=1)
        self.assertEqual(self.backend.documents[ident]['_source']['revision_expiry'], [_DEADLINE])

    def test_correction_can_supply_its_own_revision_policy_explicitly(self):
        corrected = self.store.correct(
            self.ident, 'Juniper Orchid third revision', 'fixture', 2,
            t_valid='2026-02-02T00:00:00Z', expires_at=_DEADLINE,
            retention_policy='suppress', request_id='explicit-correction-retention')
        self.assertEqual(corrected['revision'], 3)
        stored = self.backend.documents[self.ident]['_source']
        self.assertIsNone(stored['expires_at'])
        self.assertEqual([(item['revision'], item['policy'], item['status'])
                          for item in stored['revision_retention']],
                         [(3, 'suppress', 'pending')])
        preview = self.store.revision_retention_preview(_AFTER)
        self.assertEqual([(item['revision'], item['policy']) for item in preview['items']],
                         [(3, 'suppress')])

    def test_revision_retention_requires_an_explicit_matching_policy(self):
        with self.assertRaisesRegex(ValueError, 'retention policy'):
            self.store.set_revision_retention(self.ident, 1, _DEADLINE, 'forget',
                                              expected_revision=2)
        with self.assertRaisesRegex(ValueError, 'revision'):
            self.store.set_revision_retention(self.ident, 9, _DEADLINE, 'delete',
                                              expected_revision=2)
        with self.assertRaisesRegex(ValueError, 'correction retention'):
            self.store.correct(self.ident, 'No Orchid', 'fixture', 2, expires_at=_DEADLINE)
        self.assertEqual(self.store.inspect(self.ident)['revision'], 2)


if __name__ == '__main__':
    unittest.main()
