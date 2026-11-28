"""Issue #23: explicit proposals and canonical half-open overlap retrieval."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from contracts.operations import UnsupportedArgument
from palimpsest.cli import build_parser, main as cli_main, payload_for
from palimpsest.freshness import FreshnessPolicy
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.temporal import normalize
from tests.retention_fixtures import assert_correction_bound


def repair_fixture(test, store, row, principal=None):
    """Confirm this synthetic source before applying any exclusion mutations."""
    evidence_hash = hashlib.sha256(row['content'].encode()).hexdigest()
    result = store.provenance_repair(
        row['id'], source_ref=__file__, source_hash=evidence_hash,
        source_version='temporal-multihop-fixture-v1', user_confirmed=True,
        principal=principal)
    test.assertTrue(result['repair_applied'], result)
    test.assertEqual(result['classification'], 'verified')
    repaired = store.inspect(row['id'], principal=principal)
    test.assertEqual(repaired['provenance_hash'], evidence_hash)
    test.assertEqual(repaired['content'], row['content'])
    return row['id']


class TemporalNormalizationTests(unittest.TestCase):
    def norm(self, value, **args):
        return normalize(value, now='2026-01-01T00:00:00Z', **args)

    def test_period_preserves_exact_source_and_uncalibrated_provenance(self):
        source = '  from 2026-03-07 to 2026-03-09  '
        row = self.norm(source, timezone='America/New_York')
        self.assertTrue(row['resolved'])
        self.assertEqual(row['input'], source)
        self.assertEqual(row['source_text'], source)
        self.assertEqual(row['start'], '2026-03-07T05:00:00Z')
        self.assertEqual(row['end'], '2026-03-09T04:00:00Z')
        self.assertEqual(row['confidence'], 'rule_based')
        self.assertFalse(row['confidence_calibrated'])
        self.assertTrue(row['inferred'])
        self.assertEqual(row['provenance']['source_span'], [0, len(source)])
        self.assertEqual(row['provenance']['timezone_source'], 'caller')
        self.assertEqual(row['policy_version'], 'temporal-interval-v1')
        self.assertEqual(row, self.norm(source, timezone='America/New_York'))

    def test_dst_days_use_calendar_boundaries_not_twenty_four_hours(self):
        for day, start, end, hours in (
            ('2026-03-08', '2026-03-08T05:00:00Z', '2026-03-09T04:00:00Z', 23),
            ('2026-11-01', '2026-11-01T04:00:00Z', '2026-11-02T05:00:00Z', 25),
        ):
            row = self.norm(day, timezone='America/New_York')
            self.assertEqual((row['start'], row['end']), (start, end))
            elapsed = FreshnessPolicy._timestamp(end) - FreshnessPolicy._timestamp(start)
            self.assertEqual(elapsed.total_seconds(), hours * 3600)

    def test_ambiguous_nonexistent_or_unanchored_expressions_remain_unresolved(self):
        for source, zone in (
            ('03/04/2026', None), ('March 2026', None), ('last spring', None),
            ('from 2026-01-01 to 2026-02-01', None),
            ('from 2026-02-30 to 2026-03-02', 'UTC'),
            ('from 2026-02-02 to 2026-02-01', 'UTC'),
            ('from 2026-02-01 to 2026-02-01', 'UTC'),
            ('transition at 2026-11-01T01:30:00', 'America/New_York'),
            ('transition at 2026-03-08T02:30:00', 'America/New_York'),
            ('from 2011-12-30 to 2012-01-01', 'Pacific/Apia'),
            ('from 2020-11-01 to 2020-11-02', 'America/Havana'),
            ('owner changed last year', None),
        ):
            with self.subTest(source=source):
                row = self.norm(source, timezone=zone)
                self.assertFalse(row['resolved'])
                self.assertEqual(row['source_text'], source)
                self.assertNotIn('start', row)
                self.assertEqual(row['confidence'], 'unresolved')

    def test_explicit_offsets_disambiguate_dst_fold_transitions(self):
        early = self.norm('transition at 2026-11-01T01:30:00-04:00')
        late = self.norm('transition at 2026-11-01T01:30:00-05:00')
        self.assertEqual(early['start'], '2026-11-01T05:30:00Z')
        self.assertEqual(late['start'], '2026-11-01T06:30:00Z')
        self.assertIsNone(early['end'])
        self.assertEqual(early['kind'], 'transition at')

    def test_open_intervals_legacy_policy_and_relative_compatibility(self):
        for source, start, end in (
            ('before 2026-02-01', None, '2026-02-01T00:00:00Z'),
            ('until 2026-02-01', None, '2026-02-01T00:00:00Z'),
            ('since 2026-02-01', '2026-02-01T00:00:00Z', None),
            ('after 2026-02-01', '2026-02-01T00:00:00Z', None),
            ('since 2026-02-01T02:00:00+0200', '2026-02-01T00:00:00Z', None),
        ):
            row = self.norm(source)
            self.assertTrue(row['resolved'])
            self.assertEqual((row['start'], row['end']), (start, end))
        self.assertEqual(self.norm('tomorrow')['normalized'], 'relative:tomorrow')
        self.assertEqual(self.norm('2026-01-01')['provenance']['timezone_source'], 'legacy_utc_calendar_policy')
        self.assertEqual(normalize('tomorrow', now='2026-01-01')['start'], '2026-01-02T00:00:00Z')
        self.assertFalse(self.norm('2026-02-30')['resolved'])

    def test_invalid_reference_or_timezone_does_not_fall_back_to_clock(self):
        for args in ({'now': 'nonsense'}, {'now': '2026-02-30'},
                     {'now': '2026-01-01T12:00:00'}, {'timezone': 'Mars/Unknown'}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                normalize('tomorrow', **args)


class TemporalIntervalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
                                     'PALIMPSEST_EMBEDDING_ENABLED': '0', 'LANGFUSE_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(self.tmp.name) / 'memory.db'
        self.store = Store(self.path, namespace='n', workspace='w')
        self.service = Service(self.store)

    def fact(self, text='archive record', start='2026-01-01T00:00:00Z', end=None, **updates):
        row = self.store.remember(text, 'fixture', category='general', t_valid='2026-01-01T00:00:00Z')
        repair_fixture(self, self.store, row)
        with self.store._connection(write=True) as db:
            values = {'t_valid': start, 't_invalid': end, **updates}
            db.execute('UPDATE memories SET ' + ','.join(k+'=?' for k in values) + ' WHERE id=?',
                       [*values.values(), row['id']])
        return row['id']

    def ids(self, **args):
        return [r['id'] for r in self.store.search('archive record', **args)]

    def test_half_open_overlap_and_open_query_bounds(self):
        old = self.fact(end='2026-02-01T00:00:00Z')
        new = self.fact(start='2026-02-01T00:00:00Z')
        self.assertEqual(self.ids(overlap_end='2026-01-01T00:00:00Z'), [])
        self.assertEqual(set(self.ids(overlap_start='2026-01-31T00:00:00Z', overlap_end='2026-02-02T00:00:00Z')), {old, new})
        self.assertEqual(self.ids(overlap_end='2026-02-01T00:00:00Z'), [old])
        self.assertEqual(self.ids(overlap_start='2026-02-01T00:00:00Z'), [new])
        self.assertEqual(self.ids(as_of='2026-02-01T00:00:00Z'), [new])
        self.assertEqual(self.ids(overlap_end='2026-01-31T19:00:00-05:00'), [old])

    def test_offset_and_dst_boundary_overlap(self):
        row = self.fact(start='2026-03-08T01:30:00-0500', end='2026-03-08T03:30:00-0400')
        self.assertEqual(self.ids(overlap_start='2026-03-08T06:30:00Z', overlap_end='2026-03-08T07:30:00Z'), [row])
        self.assertEqual(self.ids(overlap_start='2026-03-08T07:30:00Z'), [])
        self.assertEqual(self.ids(as_of='2026-03-08T03:00:00-04:00'), [row])
        self.assertEqual(self.ids(as_of='2026-03-08T03:30:00-04:00'), [])

    def test_point_and_overlap_share_exact_submillisecond_boundaries(self):
        row = self.fact(start='2026-03-08T06:30:00.000001Z', end='2026-03-08T06:30:00.000003Z')
        self.assertEqual(self.ids(overlap_start='2026-03-08T01:30:00.000001-05:00',
                                  overlap_end='2026-03-08T06:30:00.000002Z'), [row])
        self.assertEqual(self.ids(as_of='2026-03-08T06:30:00.000001Z'), [row])
        self.assertEqual(self.ids(as_of='2026-03-08T06:30:00.000003Z'), [])
        self.assertEqual(self.ids(overlap_start='2026-03-08T06:30:00.000003Z'), [])

    def test_corrections_are_returned_only_in_their_actual_intervals(self):
        old = self.fact('archive record old')
        new = assert_correction_bound(self.store, self.store.correct(old, 'archive record new', 'fixture:correction', t_valid='2026-02-01T00:00:00Z'))['id']
        self.assertEqual(self.ids(overlap_end='2026-02-01T00:00:00Z'), [old])
        self.assertEqual(self.ids(overlap_start='2026-02-01T00:00:00Z'), [new])
        self.assertEqual(set(self.ids(overlap_start='2026-01-15T00:00:00Z', overlap_end='2026-02-15T00:00:00Z')), {old, new})
        self.assertEqual(self.ids(as_of='2026-01-15T00:00:00Z'), [old])
        self.assertEqual(self.ids(as_of='2026-02-01T00:00:00Z'), [new])
        self.store.forget(new)
        self.assertEqual(self.ids(overlap_end='2026-03-01T00:00:00Z'), [])

    def test_permanent_scope_provenance_conflict_preference_and_retention_gates(self):
        good = self.fact()
        for values in (
            {'category': 'secret'}, {'category': 'prompt_injection'}, {'category': 'do_not_remember'},
            {'category': 'deleted'}, {'category': 'query_negative'}, {'status': 'tombstoned'},
            {'status': 'superseded'}, {'status': 'deleted'}, {'namespace': 'elsewhere'},
            {'workspace': 'elsewhere'}, {'visibility': 'private', 'owner_agent': 'other'},
            {'source': 'canary'}, {'provenance_complete': 0}, {'support_score': 0.1},
            {'conflict_status': 'unresolved'}, {'memory_type': 'preference', 'preference_state': 'expired'},
        ):
            self.fact(**values)
        expired = self.fact()
        self.service.dispatch('set_retention', {'fact_id': expired, 'expires_at': '2001-01-01T00:00:00Z'})
        invalid = self.fact()
        self.service.dispatch('set_retention', {'fact_id': invalid, 'expires_at': '2999-01-01T00:00:00Z'})
        with self.store._connection(write=True) as db:
            db.execute("UPDATE retention SET expires_at='malformed' WHERE fact_id=?", (invalid,))
        args = {'query': 'archive record', 'overlap_start': '2026-01-01T00:00:00Z'}
        for operation in ('search', 'search_hybrid'):
            rows = self.service.dispatch(operation, args)['results']
            self.assertEqual([r['id'] for r in rows], [good])
            self.assertEqual(rows[0]['citation']['fact_id'], good)
            self.assertEqual(rows[0]['query_support_evidence_ids'], [good])
        self.fact(category='operational')
        self.assertEqual(self.ids(prefetch=True, overlap_start=args['overlap_start']), [good])

    def test_invalid_stored_intervals_fail_closed(self):
        for start, end in (('2026-01-01', 'malformed'), ('2026-02-01', '2026-01-01'),
                           ('2026-01-01', '2026-01-01'), ('2026-02-30', None)):
            self.fact(start=start, end=end)
        self.assertEqual(self.ids(overlap_start='2025-01-01T00:00:00Z'), [])

    def test_correction_preserves_end_retention_and_revision_citation(self):
        old = self.fact('archive record old', end='2026-03-01T00:00:00Z')
        self.service.dispatch('set_retention', {'fact_id': old, 'expires_at': '2026-02-15T00:00:00.000003Z'})
        new = assert_correction_bound(self.store, self.store.correct(old, 'archive record new', 'fixture:correction', t_valid='2026-02-01T00:00:00Z'))['id']
        with patch.object(self.store, '_now', return_value='2026-02-15T00:00:00.000002Z'):
            rows = self.store.search('archive record', overlap_start='2026-02-01T00:00:00Z')
            self.assertEqual([r['id'] for r in rows], [new])
            self.assertEqual(rows[0]['citation']['fact_id'], old)
            self.assertEqual(rows[0]['citation']['revision_id'], new)
            self.assertEqual(self.ids(overlap_start='2026-03-01T00:00:00Z'), [])
        with patch.object(self.store, '_now', return_value='2026-02-15T00:00:00.000003Z'):
            self.assertEqual(self.ids(overlap_start='2026-01-01T00:00:00Z'), [])
        self.assertEqual(self.ids(as_of='2026-02-15T00:00:00.000002Z'), [new])
        self.assertEqual(self.ids(as_of='2026-02-15T00:00:00.000003Z'), [])

    def test_no_synthesis_across_disjoint_periods_or_unsupported_modifiers(self):
        self.fact('Atlas owner is Mira', end='2026-02-01T00:00:00Z')
        self.fact('Mira team is Polaris', start='2026-02-01T00:00:00Z')
        rows = self.store.search('Atlas owner team', overlap_start='2026-01-01T00:00:00Z')
        self.assertEqual(rows, [])
        self.fact('archive record')
        self.assertEqual(self.store.search('archive record encryption key', overlap_start='2026-01-01T00:00:00Z'), [])

    def test_validation_before_empty_candidate_query_and_unsupported_pagination(self):
        for args in (
            {'overlap_start': '2026-01-01'}, {'overlap_end': '2026-11-01T01:30:00'},
            {'overlap_start': '03/04/2026'}, {'overlap_end': '2026-02-30T00:00:00Z'},
            {'overlap_start': '2026-02-01T00:00:00Z', 'overlap_end': '2026-01-01T00:00:00Z'},
            {'overlap_start': '2026-02-01T00:00:00Z', 'overlap_end': '2026-02-01T00:00:00Z'},
            {'overlap_start': '2026-02-01T00:00:00Z', 'as_of': '2026-02-01T00:00:00Z'},
        ):
            for operation in ('search', 'search_hybrid'):
                with self.subTest(args=args, op=operation), self.assertRaises(ValueError):
                    self.service.dispatch(operation, dict(query='the', **args))
        for operation in ('search_page', 'embedding_search'):  # temporal_graph_query retired in 0.6.0
            with self.subTest(op=operation), self.assertRaises(UnsupportedArgument):
                self.service.dispatch(operation, {'query': 'archive record', 'overlap_start': '2026-01-01T00:00:00Z'})

    def test_interval_hybrid_never_calls_optional_engine_and_queries_do_not_mutate(self):
        self.fact()
        with self.store._connection() as db:
            before = '\n'.join(db.iterdump())
        with patch.object(self.service.research, 'configured_hybrid_search', side_effect=AssertionError('optional engine called')):
            rows = self.service.dispatch('search_hybrid', {'query': 'archive record', 'overlap_start': '2026-01-01T00:00:00Z'})['results']
        self.assertEqual(rows[0]['retrieval_method'], 'deterministic-interval')
        proposal = self.service.dispatch('temporal_normalize', {'value': 'from 2026-01-01 to 2026-02-01', 'timezone': 'UTC', 'now': '2026-01-01'})
        self.assertTrue(proposal['resolved'])
        with self.store._connection() as db:
            self.assertEqual(before, '\n'.join(db.iterdump()))

    def test_pagination_refuses_filters_on_initial_request_and_existing_cursor_without_snapshot_writes(self):
        self.fact('archive record first')
        self.fact('archive record second')
        page = self.service.dispatch('search_page', {'query': 'archive record', 'limit': 1})
        self.assertIsNotNone(page['next_cursor'])
        def snapshot_state(db):
            return {table: [tuple(r) for r in db.execute('SELECT * FROM ' + table)]
                    for table in ('search_page_snapshots', 'search_page_state', 'memories')}
        with self.store._connection() as db:
            before = snapshot_state(db)
        for cursor in (None, page['next_cursor']):
            for field in ('overlap_start', 'overlap_end'):
                with self.subTest(cursor=bool(cursor), field=field), self.assertRaises(UnsupportedArgument):
                    self.service.dispatch('search_page', {'query': 'archive record', 'limit': 1,
                        'cursor': cursor, field: '2026-02-01T00:00:00Z'})
        with self.store._connection() as db:
            # Existing rejection audits are allowed, never snapshot/memory writes.
            self.assertEqual(before, snapshot_state(db))

    def test_normalization_works_through_read_only_service_without_auxiliary_writers(self):
        service = Service(Store(self.path, namespace='n', workspace='w', read_only=True))
        self.assertIsNone(service.improvements)
        args = {'value': 'from 2026-01-01 to 2026-02-01', 'now': '2026-01-01', 'timezone': 'UTC'}
        self.assertEqual(service.dispatch('temporal_normalize', args), normalize(**args))

    def test_cli_search_and_normalize_forward_without_implicit_db_for_normalization(self):
        fact = self.fact()
        args = build_parser().parse_args(['search', 'archive record', '--overlap-start', '2026-01-01T00:00:00Z'])
        self.assertEqual(payload_for(args)['overlap_start'], '2026-01-01T00:00:00Z')
        for tail in (['search', 'archive record', '--overlap-start', '2026-01-01T00:00:00Z'],
                     ['temporal-normalize', 'from 2026-01-01 to 2026-02-01', '--timezone', 'UTC', '--now', '2026-01-01']):
            output = io.StringIO()
            db = self.path if tail[0] == 'search' else Path(self.tmp.name) / 'must-not-exist' / 'db'
            with patch.object(sys, 'argv', ['palimpsest', '--db', str(db), '--namespace', 'n', '--workspace', 'w', *tail]), contextlib.redirect_stdout(output):
                cli_main()
            result = json.loads(output.getvalue())
            if tail[0] == 'search':
                self.assertEqual([r['id'] for r in result['results']], [fact])
            else:
                self.assertTrue(result['resolved'])
                self.assertFalse(db.parent.exists())


if __name__ == '__main__':
    unittest.main()
