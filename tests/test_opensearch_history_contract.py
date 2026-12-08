"""Compare temporal revision eligibility with SQLite, without a live index."""
import copy
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

START = '2026-01-01T00:00:00Z'
FIRST_EDIT = '2026-02-01T01:00:00.000001+01:00'
BEFORE_FIRST_EDIT = '2026-02-01T00:00:00Z'
SECOND_EDIT = '2026-02-01T00:00:00.000002Z'
QUERY = 'Orchid archive'


class OpenSearchHistoryContractTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
            'PALIMPSEST_EMBEDDING_ENABLED': '0',
            'LANGFUSE_ENABLED': '0',
        })
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sqlite = Store(Path(tmp.name) / 'history.sqlite3', namespace='contract', workspace='history')
        self.backend = OpenSearchFixture()
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'contract', 'history')
        self.authority.initialize()
        self.sqlite_ids = []
        self.revisions = []

    def remember(self):
        args = ('Copper Orchid archive', 'fixture:original')
        sql = remember_verified(self.sqlite, *args, category='fact', t_valid=START)
        doc = self.authority.remember(*args, category='fact', t_valid=START)
        self.sqlite_ids.append(sql['id'])
        self.revisions.append(doc)
        self.ident = doc['id']

    def correct(self, content, source, effective):
        sql = self.sqlite.correct(self.sqlite_ids[-1], content, source, t_valid=effective)
        doc = self.authority.correct(self.ident, content, source, len(self.revisions), t_valid=effective)
        self.sqlite_ids.append(sql['id'])
        self.revisions.append(doc)

    @staticmethod
    def payload(row):
        return row['content'], row['source'], row['category']

    def assert_temporal_parity(self, revisions, **window):
        # SQLite assigns a new fact ID on each correction; authority keeps one
        # ID and increments the revision. Compare eligibility, not engine rank.
        ordinals = {ident: n for n, ident in enumerate(self.sqlite_ids, 1)}
        sqlite_rows = self.sqlite.search(QUERY, **window)
        expected = sorted((ordinals[row['id']], *self.payload(row)) for row in sqlite_rows)
        self.assertEqual([row[0] for row in expected], revisions)
        rows = self.authority.search(QUERY, **window)
        self.assertTrue(all(row['id'] == self.ident for row in rows), rows)
        self.assertEqual(sorted((row['revision'], *self.payload(row)) for row in rows), expected)

    def assert_inspected_lineage(self):
        inspected = self.authority.inspect(self.ident)
        self.assertEqual({key: inspected[key] for key in self.revisions[-1]}, self.revisions[-1])
        history_fields = ('revision', 'updated_at', 'content', 'source', 'category')
        self.assertEqual(inspected['history'], [
            {key: row[key] for key in history_fields} for row in self.revisions[:-1]
        ])

    def test_authority_refuses_duplicate_retained_revision_in_lineage(self):
        self.remember()
        self.correct('Silver Orchid archive', 'fixture:first-edit', FIRST_EDIT)
        self.correct('Golden Orchid archive', 'fixture:second-edit', SECOND_EDIT)
        corrupted = copy.deepcopy(self.backend.documents[self.ident])
        corrupted['_source']['correction_events'] = []  # Legacy rows may omit events.
        corrupted['_source']['history'][1]['revision'] = corrupted['_source']['history'][0]['revision']
        corrupted['_source']['temporal_history'] = corrupted['_source']['temporal_history'][:1]
        self.backend.documents[self.ident] = corrupted
        with self.assertRaisesRegex(RuntimeError, 'invalid OpenSearch authority readback'):
            self.authority.inspect(self.ident)
        self.assertEqual(self.authority.search(QUERY, as_of=BEFORE_FIRST_EDIT), [])

    def test_reopened_authority_matches_sqlite_across_microsecond_windows(self):
        self.remember()
        self.correct('Silver Orchid archive', 'fixture:first-edit', FIRST_EDIT)
        self.correct('Golden Orchid archive', 'fixture:second-edit', SECOND_EDIT)
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'contract', 'history')
        self.assert_inspected_lineage()
        for window, expected in (
            (dict(as_of=BEFORE_FIRST_EDIT), [1]),
            (dict(as_of='2026-01-31T19:00:00.000001-05:00'), [2]),
            (dict(as_of=SECOND_EDIT), [3]),
            (dict(overlap_start=FIRST_EDIT, overlap_end=SECOND_EDIT), [2]),
            (dict(overlap_start=BEFORE_FIRST_EDIT, overlap_end=SECOND_EDIT), [1, 2]),
            (dict(overlap_end=FIRST_EDIT), [1]),
            (dict(overlap_start=FIRST_EDIT), [2, 3]),
            (dict(overlap_start=START, overlap_end='2026-03-01T00:00:00Z'), [1, 2, 3]),
        ):
            with self.subTest(window=window):
                self.assert_temporal_parity(expected, **window)

    def test_stale_and_backdated_corrections_leave_the_lineage_unchanged(self):
        self.remember()
        self.correct('Silver Orchid archive', 'fixture:first-edit', FIRST_EDIT)
        saved = copy.deepcopy(self.backend.documents[self.ident])
        rejected = ('Rejected Orchid archive', 'fixture:rejected')
        with self.assertRaisesRegex(WriteConflict, 'revision changed'):
            self.authority.correct(self.ident, *rejected, 1, t_valid=SECOND_EDIT)
        with self.assertRaisesRegex(ValueError, 'active leaf'):
            self.sqlite.correct(self.sqlite_ids[0], *rejected, t_valid=SECOND_EDIT)
        with self.assertRaisesRegex(ValueError, 'validity interval'):
            self.authority.correct(self.ident, *rejected, 2, t_valid=BEFORE_FIRST_EDIT)
        with self.assertRaisesRegex(ValueError, 'validity interval'):
            self.sqlite.correct(self.sqlite_ids[1], *rejected, t_valid=BEFORE_FIRST_EDIT)
        self.assertEqual(self.backend.documents[self.ident], saved)
        self.assert_inspected_lineage()
        self.assert_temporal_parity([1, 2], overlap_start=START)
        self.correct('Golden Orchid archive', 'fixture:second-edit', SECOND_EDIT)
        self.assert_inspected_lineage()
        self.assert_temporal_parity([1, 2, 3], overlap_start=START)

    def same_instant_lineage(self):
        self.remember()
        self.correct('Silver Orchid archive', 'fixture:first-edit', FIRST_EDIT)
        self.correct('Golden Orchid archive', 'fixture:second-edit', '2026-02-01T00:00:00.000001Z')

    def test_same_effective_instant_retains_audit_history_but_point_recall_selects_latest(self):
        self.same_instant_lineage()
        self.assert_inspected_lineage()
        self.assert_temporal_parity([1], as_of=BEFORE_FIRST_EDIT)
        self.assert_temporal_parity([3], as_of=FIRST_EDIT)

    def test_overlap_excludes_zero_duration_revision(self):
        self.same_instant_lineage()
        self.assert_temporal_parity([1, 3], overlap_start=BEFORE_FIRST_EDIT, overlap_end=SECOND_EDIT)

    def test_stale_candidate_cannot_authorize_history_after_another_correction(self):
        self.remember()
        self.correct('Silver Orchid archive', 'fixture:first-edit', FIRST_EDIT)
        self.assert_temporal_parity([1], as_of=BEFORE_FIRST_EDIT)
        self.backend.stale = [copy.deepcopy(self.backend.documents[self.ident])]
        self.correct('Golden Orchid archive', 'fixture:second-edit', SECOND_EDIT)
        # The ID is still active and revision 1 still eligible, but the search
        # hit's CAS version is no longer the authoritative parent version.
        self.assertEqual(self.authority.search(QUERY, as_of=BEFORE_FIRST_EDIT), [])
        self.backend.stale = None
        self.assert_temporal_parity([1], as_of=BEFORE_FIRST_EDIT)

    def test_stale_historical_end_cannot_authorize_predecessor_evidence(self):
        self.remember()
        digest = hashlib.sha256(self.revisions[0]['content'].encode()).hexdigest()
        self.correct('Silver Orchid archive', 'fixture:first-edit', FIRST_EDIT)
        old = self.sqlite_ids[0]
        check = self.authority._revalidate_temporal_revision
        for window, expected in (
            (dict(as_of=BEFORE_FIRST_EDIT), True),
            (dict(as_of=FIRST_EDIT), False),
            (dict(overlap_start=FIRST_EDIT, overlap_end=SECOND_EDIT), False),
        ):
            with self.subTest(window=window):
                rows = self.sqlite.search(QUERY, as_of=window.get('as_of'),
                                          overlap_start=window.get('overlap_start'),
                                          overlap_end=window.get('overlap_end'))
                self.assertEqual(old in {r['id'] for r in rows}, expected)
                self.assertEqual(check(self.ident, 1, digest, **window), expected)

        # A fresh read can still contain a stale projection of the closed
        # interval. The retained correction event has the actual boundary.
        self.backend.documents[self.ident]['_source']['temporal_history'][0]['valid_to'] = SECOND_EDIT
        for window in (dict(as_of=FIRST_EDIT), dict(overlap_start=FIRST_EDIT, overlap_end=SECOND_EDIT)):
            with self.subTest(stale_window=window, path='recall'):
                self.assert_temporal_parity([2], **window)
            with self.subTest(stale_window=window, path='provenance'):
                self.assertFalse(check(self.ident, 1, digest, **window))
        self.assertEqual(self.authority.inspect(self.ident)['revision'], 2)
        self.assertEqual([row['revision'] for row in self.authority.search(QUERY)], [2])

    def test_stale_successor_start_cannot_authorize_temporal_recall_or_provenance(self):
        self.remember()
        self.correct('Silver Orchid archive', 'fixture:first-edit', FIRST_EDIT)
        digest = hashlib.sha256(self.revisions[1]['content'].encode()).hexdigest()
        check = self.authority._revalidate_temporal_revision
        row = self.backend.documents[self.ident]['_source']
        for location in ('tip', 'history'):
            if location == 'history':
                self.correct('Golden Orchid archive', 'fixture:second-edit', SECOND_EDIT)
                row = self.backend.documents[self.ident]['_source']
                row = next(item for item in row['temporal_history'] if item['revision'] == 2)
            with self.subTest(location=location, projection='valid'):
                self.assert_temporal_parity([2], as_of=FIRST_EDIT)
                self.assertTrue(check(self.ident, 2, digest, as_of=FIRST_EDIT))
            correct_start = row['valid_from']
            row['valid_from'] = BEFORE_FIRST_EDIT
            try:
                for window in (dict(as_of=BEFORE_FIRST_EDIT),
                               dict(overlap_start=BEFORE_FIRST_EDIT, overlap_end=FIRST_EDIT)):
                    with self.subTest(location=location, window=window, path='recall'):
                        self.assert_temporal_parity([1], **window)
                    with self.subTest(location=location, window=window, path='provenance'):
                        self.assertFalse(check(self.ident, 2, digest, **window))
                with self.subTest(location=location, path='no interval repair'):
                    self.assertEqual(self.authority.search(QUERY, as_of=FIRST_EDIT), [])
                    self.assertFalse(check(self.ident, 2, digest, as_of=FIRST_EDIT))
                if location == 'tip':
                    with self.subTest(location=location, path='default recall'):
                        self.assertEqual([r['revision'] for r in self.authority.search(QUERY)], [2])
            finally:
                row['valid_from'] = correct_start

    def test_retention_revisions_preserve_correction_start_for_temporal_reads(self):
        self.remember()
        self.correct('Silver Orchid archive', 'fixture:first-edit', FIRST_EDIT)
        digest = hashlib.sha256(self.revisions[1]['content'].encode()).hexdigest()
        check = self.authority._revalidate_temporal_revision
        expiry = '2099-12-31T00:00:00Z'
        for revision in (2, 3):
            receipt = self.authority.set_retention(self.ident, expiry, expected_revision=revision)
            self.assertEqual(receipt['revision'], revision + 1)
        self.assertEqual([row['revision'] for row in self.authority.search(QUERY, as_of=FIRST_EDIT)], [4])
        self.assertTrue(check(self.ident, 4, digest, as_of=FIRST_EDIT))
        for location in ('tip', 'history'):
            if location == 'history':
                self.authority.correct(self.ident, 'Golden Orchid archive', 'fixture:second-edit', 4,
                                       t_valid=SECOND_EDIT)
            row = self.backend.documents[self.ident]['_source']
            projection = row if location == 'tip' else row['temporal_history'][-1]
            start = projection['valid_from']
            self.assertEqual(projection['revision'], 4)
            self.assertTrue(check(self.ident, 4, digest, as_of=FIRST_EDIT))
            projection['valid_from'] = BEFORE_FIRST_EDIT
            try:
                for window in (dict(as_of=BEFORE_FIRST_EDIT),
                               dict(overlap_start=BEFORE_FIRST_EDIT, overlap_end=FIRST_EDIT)):
                    with self.subTest(location=location, window=window, path='recall'):
                        self.assert_temporal_parity([1], **window)
                    with self.subTest(location=location, window=window, path='provenance'):
                        self.assertFalse(check(self.ident, 4, digest, **window))
            finally:
                projection['valid_from'] = start

    def test_overlap_scores_each_revision_with_its_own_vector(self):
        self.remember()
        self.correct('Steel Otter archive', 'fixture:first-edit', FIRST_EDIT)
        self.correct('Golden Orchid archive', 'fixture:second-edit', SECOND_EDIT)
        # The fixture gives every row as a candidate; local scoring must join
        # the right vector with each revision rather than reuse the parent tip.
        for query, expected in ((QUERY, [1, 3]), ('Otter archive', [2])):
            with self.subTest(query=query):
                rows = self.authority.search(query, overlap_start=START)
                self.assertEqual(sorted((r['revision'], r['id'], r['embedding_score']) for r in rows),
                                 [(n, self.ident, 1.0) for n in expected])


if __name__ == '__main__':
    unittest.main()
