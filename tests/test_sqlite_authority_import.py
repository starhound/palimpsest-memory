import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.research import ResearchLayer
from palimpsest.sqlite_authority_import import import_current_records
from palimpsest.sqlite_opensearch_migration import MigrationRefused, deterministic_id
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
from tests.test_sqlite_opensearch_migration import source_db


_PREFLIGHT = '/_search?allow_partial_search_results=false&search_pipeline=_none&preference=_primary'
_EXACT_COUNT = {'size': 0, 'track_total_hits': True, '_source': False, 'query': {'match_all': {}}}


class ChangingEmbeddings(Embeddings):
    def __init__(self):
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        if self.failed:
            raise RuntimeError('embedding offline')
        vector = (.6, .8) if self.calls % 2 else (.8, .6)
        return EmbeddingBatch(self.model_id, 2, tuple(vector for _ in texts))


class ImportBackend(OpenSearchFixture):
    hidden = frozenset()

    def _request(self, method, path, body=None, **kwargs):
        shards = {'total': 1, 'successful': 1, 'failed': 0}
        if path == _PREFLIGHT:
            assert method == 'GET' and body == _EXACT_COUNT
            return {'timed_out': False, '_shards': {**shards, 'skipped': 0},
                    'hits': {'total': {'value': len(self.documents.keys() - self.hidden), 'relation': 'eq'}, 'hits': []}}
        if path == '/_refresh':
            assert method == 'POST' and body is None and not kwargs
            self.hidden = frozenset()
            return {'_shards': shards}
        return super()._request(method, path, body, **kwargs)


def corrected_store(path, namespace='n', workspace='w'):
    store = Store(path, namespace=namespace, workspace=workspace)
    root = remember_verified(store, 'copper orchid version one', 'source 1', category='fact',
                             t_valid='2026-01-01T00:00:00Z')
    middle = store.correct(root['id'], 'copper orchid version two', 'source 2',
                           t_valid='2026-02-01T00:00:00Z', event_request_id='correction 1')
    leaf = store.correct(middle['id'], 'copper orchid version three', 'source 3',
                         t_valid='2026-03-01T00:00:00Z', event_request_id='correction 2')
    return store, root, middle, leaf


class ImportTests(unittest.TestCase):
    def test_historical_lexical_import_preserves_projection_and_exact_replay(self):
        self.source.unlink()
        store, root, middle, tip = corrected_store(self.source)
        self.backend = ImportBackend()
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'n', 'w', historical_lexical=True)
        self.authority.initialize()
        report = self.run_import(allow_source_vector_cleanup=True)
        self.assertEqual((report['verified_count'], report['verified_revision_count']), (1, 3))
        ident = deterministic_id(store.health()['database_identity'], 'n', 'w', root['id'])
        row = self.backend.documents[ident]['_source']
        self.assertEqual([item['content'] for item in row['temporal_history']], [root['content'], middle['content']])
        self.assertEqual(row['content'], tip['content'])
        self.assertEqual(self.run_import(allow_source_vector_cleanup=True), report)
        self.assertEqual(self.backend.next_sequence, 1)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / 'source.db'
        self.checkpoint = Path(tmp.name) / 'checkpoint.json'
        source_db(self.source, [('m1', 'n', 'w', 'Copper Orchid', 'test', 'fact', 'active', '2026-01-01T00:00:00Z'),
                                ('m2', 'n', 'w', 'Other fact', 'test', 'general', 'active', '2026-01-01T00:00:00Z')])
        self.backend = ImportBackend()
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'n', 'w')
        self.authority.initialize()

    def run_import(self, **kwargs):
        return import_current_records(self.source, self.authority, checkpoint_path=self.checkpoint, **kwargs)

    def test_current_fact_import_is_readable_by_authority_and_replays(self):
        before = self.source.read_bytes()
        report = self.run_import()
        ident = deterministic_id('source-fixture-1', 'n', 'w', 'm1')
        self.assertEqual(report['verified_count'], 2)
        self.assertEqual(self.authority.inspect(ident)['content'], 'Copper Orchid')
        self.assertEqual(self.authority.inspect(ident)['updated_at'], '2026-01-01T00:00:00Z')
        self.assertEqual(self.run_import()['verified_count'], 2)
        self.assertEqual(self.backend.next_sequence, 2)
        self.assertEqual(self.source.read_bytes(), before)

    def test_isolated_root_interval_is_preserved_in_destination_readback(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("UPDATE memories SET t_valid=?, t_invalid=? WHERE id='m1'",
                       ('2026-01-02T00:00:00.123456Z', '2026-02-01T00:00:00.654321Z'))
            db.execute("UPDATE memories SET created_at='2026-01-01T01:00:00.123000+01:00' WHERE id='m1'")
            db.commit()
        ident = deterministic_id('source-fixture-1', 'n', 'w', 'm1')
        report = self.run_import()
        saved = self.backend.documents[ident]['_source']
        self.assertEqual(report['verified_count'], 2)
        self.assertEqual(saved['updated_at'], '2026-01-01T01:00:00.123000+01:00')
        self.assertEqual(saved['valid_from'], '2026-01-02T00:00:00.123456Z')
        self.assertEqual(saved['valid_to'], '2026-02-01T00:00:00.654321Z')
        self.assertEqual(self.run_import()['verified_count'], 2)

    def test_active_created_at_precision_refuses_before_side_effects(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("UPDATE memories SET created_at=? WHERE id='m2'", ('2026-01-01T00:00:00.000001Z',))
            db.commit()
        before = self.source.read_bytes()
        self.authority.embedder = ChangingEmbeddings()
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), patch.object(self.backend, '_request', wraps=self.backend._request) as request:
                with self.assertRaisesRegex(MigrationRefused, r'^active created_at has sub-millisecond precision in indexed updated_at$'):
                    self.run_import(dry_run=dry_run)
                request.assert_not_called()
                self.assertEqual(self.authority.embedder.calls, 0)
                self.assertEqual(self.backend.documents, {})
                self.assertFalse(self.checkpoint.exists())
                self.assertEqual(self.source.read_bytes(), before)

    def test_invalid_or_linked_lineage_is_refused_without_writes(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("UPDATE memories SET t_valid=?, t_invalid=? WHERE id='m1'",
                       ('2026-02-01T00:00:00Z', '2026-01-02T00:00:00Z'))
            db.commit()
        with self.assertRaisesRegex(MigrationRefused, 'interval'):
            self.run_import()
        self.assertEqual(self.backend.documents, {})
        self.assertFalse(self.checkpoint.exists())

    def test_linked_correction_lineage_is_explicitly_refused(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("UPDATE memories SET parent_id='m1', chain_root='m1' WHERE id='m2'")
            db.commit()
        with self.assertRaises(MigrationRefused):
            self.run_import()
        self.assertEqual(self.backend.documents, {})
        self.assertFalse(self.checkpoint.exists())

    def test_store_correction_chain_imports_atomically_with_native_lineage(self):
        self.source.unlink()
        store, root, middle, leaf = corrected_store(self.source)
        before = self.source.read_bytes()
        ident = deterministic_id(store.health()['database_identity'], 'n', 'w', root['id'])
        self.authority.embedder = ChangingEmbeddings()
        with self.assertRaisesRegex(MigrationRefused, 'cleanup obligations'):
            self.run_import()
        self.assertFalse(self.checkpoint.exists())
        def run_chain(**kwargs):
            return self.run_import(allow_source_vector_cleanup=True, **kwargs)
        dry = run_chain(dry_run=True)
        self.assertEqual((dry['planned_count'], dry['planned_revision_count']), (1, 3))
        self.assertFalse(self.checkpoint.exists())
        self.assertEqual(self.authority.embedder.calls, 0)

        write = self.authority._write
        def interrupt(*args):
            write(*args)
            raise OSError('lost correction acknowledgment')
        with patch.object(self.authority, '_write', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'lost correction acknowledgment'):
                run_chain(batch_size=1)
        self.assertEqual(json.loads(self.checkpoint.read_text())['cursor'], 0)
        self.assertEqual(set(self.backend.documents), {ident})

        provider = ChangingEmbeddings()
        provider.failed = True
        self.authority = OpenSearchAuthority(self.backend, provider, 'n', 'w')
        report = run_chain()
        self.assertEqual((report['verified_count'], report['verified_revision_count'], report['remote_count']), (1, 3, 1))
        self.assertEqual(report['source_only_cleanup_count'], 2)
        self.assertEqual(self.backend.next_sequence, 1)
        self.assertEqual(provider.calls, 0)
        public = self.authority.inspect(ident)
        self.assertEqual((public['revision'], public['content']), (3, leaf['content']))
        self.assertEqual([row['content'] for row in public['history']], [root['content'], middle['content']])
        doc = self.authority._read(ident)
        assert doc is not None
        native = doc['_source']
        self.assertEqual(native['valid_from'], leaf['t_valid'])
        self.assertEqual([(h['valid_from'], h['valid_to']) for h in native['temporal_history']],
                         [(root['t_valid'], middle['t_valid']), (middle['t_valid'], leaf['t_valid'])])
        self.assertEqual([e['event_id'] for e in native['correction_events']],
                         [r['correction_event_id'].replace('-', '') for r in (middle, leaf)])
        self.assertEqual([e['request_id'] for e in native['correction_events']], ['correction 1', 'correction 2'])
        self.assertEqual(json.loads(self.checkpoint.read_text())['lineage'][ident]['revision_ids'],
                         [root['id'], middle['id'], leaf['id']])
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(run_chain()['verified_revision_count'], 3)
        self.backend.documents[ident]['_source']['correction_events'][0]['actor'] = 'different actor'
        with self.assertRaisesRegex(MigrationRefused, 'final readback mismatch'):
            run_chain()

    def test_store_due_retention_hold_refuses_dry_run_and_apply(self):
        self.source.unlink()
        store, _, _, fact = corrected_store(self.source)
        self.assertEqual(fact['provenance_status'], 'verified')

        def run_store_import(**kwargs):
            return self.run_import(allow_source_vector_cleanup=True, **kwargs)

        # The same verified fact and scope are admissible before adding retention.
        self.assertEqual(run_store_import(dry_run=True)['planned_count'], 1)
        self.assertFalse(self.checkpoint.exists())
        sequence = self.backend.next_sequence
        expires_at = '2026-01-02T00:00:00Z'
        self.assertEqual(ResearchLayer(store).set_retention(fact['id'], expires_at, policy='hold'),
                         {'fact_id': fact['id'], 'expires_at': expires_at, 'policy': 'hold'})

        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaisesRegex(MigrationRefused, 'outside.*migration scope'):
                    run_store_import(dry_run=dry_run)
                self.assertEqual(self.backend.documents, {})
                self.assertEqual(self.backend.next_sequence, sequence)
                self.assertFalse(self.checkpoint.exists())

    def test_sqlite_delete_deadline_cannot_be_imported_as_native_soft_expiry(self):
        self.source.unlink()
        store, _, _, fact = corrected_store(self.source)
        self.assertEqual(self.run_import(dry_run=True, allow_source_vector_cleanup=True)['planned_count'], 1)

        deadline = '2099-01-01T00:00:00Z'
        policy = {'fact_id': fact['id'], 'expires_at': deadline, 'policy': 'delete'}
        self.assertEqual(ResearchLayer(store).set_retention(**policy), policy)
        with closing(sqlite3.connect(self.source.as_uri() + '?mode=ro', uri=True)) as db:
            self.assertEqual(db.execute('SELECT fact_id, expires_at, policy FROM retention').fetchall(),
                             [(fact['id'], deadline, 'delete')])
        before = self.source.read_bytes()
        sequence = self.backend.next_sequence
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaisesRegex(MigrationRefused, 'outside.*migration scope'):
                    self.run_import(dry_run=dry_run, allow_source_vector_cleanup=True)
                self.assertEqual(self.backend.documents, {})
                self.assertEqual(self.backend.next_sequence, sequence)
                self.assertFalse(self.checkpoint.exists())
                self.assertEqual(self.source.read_bytes(), before)

    def test_sqlite_owned_global_fact_cannot_be_imported_as_workspace_fact(self):
        self.source.unlink()
        def seed(path, **ownership):
            store = Store(path, namespace='n', workspace='w')
            root = remember_verified(store, 'Copper Orchid draft', 'test', category='fact',
                                     t_valid='2026-01-01T00:00:00Z', **ownership)
            return store.correct(root['id'], 'Copper Orchid', 'test', t_valid='2026-02-01T00:00:00Z',
                                 event_request_id='fixture-correction')

        seed(self.source)
        self.assertEqual(self.run_import(dry_run=True, allow_source_vector_cleanup=True)['planned_count'], 1)
        with tempfile.TemporaryDirectory() as owned:
            self.source = Path(owned) / 'source.db'
            self.assert_owned_fact_import_refused(seed(self.source, owner_agent='fixture-agent',
                                                        owner_deployment='fixture-deployment'))

    def assert_owned_fact_import_refused(self, row):
        self.assertEqual((row['visibility'], row['owner_agent'], row['owner_deployment']),
                         ('global', 'fixture-agent', 'fixture-deployment'))
        before = self.source.read_bytes()
        backend_before = dict(self.backend.documents)
        sequence = self.backend.next_sequence
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), patch.object(
                self.authority.embedder, 'embed', side_effect=AssertionError('unexpected embedding')
            ), patch.object(self.backend, '_request', wraps=self.backend._request) as request:
                with self.assertRaisesRegex(MigrationRefused, 'outside.*migration scope'):
                    self.run_import(dry_run=dry_run, allow_source_vector_cleanup=True)
                request.assert_not_called()
                self.assertEqual(self.backend.documents, backend_before)
                self.assertEqual(self.backend.next_sequence, sequence)
                self.assertFalse(self.checkpoint.exists())
                self.assertEqual(self.source.read_bytes(), before)

    def assert_deadline_only_mismatch(self, store, fact, ident, revision, policy, reason):
        deadline = '2099-01-02T01:00:00+01:00'
        before_due = '2099-01-01T23:59:59Z'
        at_due = '2099-01-02T00:00:00Z'
        ResearchLayer(store).set_retention(fact['id'], deadline, policy=policy)
        # Model the unsafe translation via the native API, not the importer.
        self.authority.set_retention(ident, deadline, expected_revision=revision)

        self.assertEqual(store.retention_preview(now=before_due)['reasons']['not_due'], 1)
        self.assertEqual(self.authority.retention_preview(before_due)['items'], [])
        sql = store.retention_preview(now=at_due)
        self.assertEqual(sql['counts'], {'scoped': 1, 'eligible': 0, 'blocked': 1})
        self.assertEqual(sql['reasons'][reason], 1)
        native = self.authority.retention_preview(at_due)
        self.assertEqual(native['counts'], {'scoped': 1, 'eligible': 1})
        self.assertEqual([item['id'] for item in native['items']], [ident])

    def test_deadline_only_translation_loses_hold_without_lineage(self):
        self.source.unlink()
        store = Store(self.source, namespace='n', workspace='w')
        fact = remember_verified(store, 'held orchid', 'source', category='fact')
        # Independent synthetic native record, not imported lineage.
        native = self.authority.remember(fact['content'], 'source', category='fact')
        self.assert_deadline_only_mismatch(store, fact, native['id'], 1, 'hold', 'policy_hold')
        # Same standalone SQLite fact and instant, changing only the policy.
        deadline = '2099-01-02T01:00:00+01:00'
        ResearchLayer(store).set_retention(fact['id'], deadline, policy='delete')
        self.assertEqual(store.retention_preview(now='2099-01-02T00:00:00Z')['reasons']['expired_delete'], 1)

    def test_deadline_only_translation_ignores_imported_correction_lineage(self):
        self.source.unlink()
        store = Store(self.source, namespace='n', workspace='w')
        root = remember_verified(store, 'copper orchid version one', 'source 1', category='fact',
                                 t_valid='2026-01-01T00:00:00Z')
        leaf = store.correct(root['id'], 'copper orchid version two', 'source 2',
                             t_valid='2026-02-01T00:00:00Z', event_request_id='correction 1')
        report = self.run_import(allow_source_vector_cleanup=True)
        self.assertEqual((report['verified_count'], report['verified_revision_count']), (1, 2))
        self.assertEqual(report['source_only_cleanup_count'], 1)
        ident = deterministic_id(store.health()['database_identity'], 'n', 'w', root['id'])
        native = self.authority.inspect(ident)
        self.assertEqual((native['revision'], native['content']), (2, leaf['content']))
        self.assertEqual([row['content'] for row in native['history']], [root['content']])
        self.assert_deadline_only_mismatch(store, leaf, ident, 2, 'delete', 'retained_material')

    def test_operational_category_does_not_widen_sqlite_import_scope(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE memories SET category='operational' WHERE id='m1'")
        sequence = self.backend.next_sequence
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaisesRegex(MigrationRefused, 'outside.*migration scope'):
                    self.run_import(dry_run=dry_run)
                self.assertEqual(self.backend.documents, {})
                self.assertEqual(self.backend.next_sequence, sequence)
                self.assertFalse(self.checkpoint.exists())

    def test_store_unrepresented_state_refused_before_any_writes(self):
        self.source.unlink()
        corrected_store(self.source)
        with closing(sqlite3.connect(self.source, isolation_level=None)) as db:
            db.execute('CREATE TABLE extra_state(id TEXT)')
            db.execute("INSERT INTO extra_state VALUES ('extra')")
        with self.assertRaisesRegex(MigrationRefused, 'outside.*migration scope'):
            self.run_import()
        self.assertEqual(self.backend.documents, {})
        self.assertFalse(self.checkpoint.exists())

    def test_dry_run_does_not_write_or_change_checkpoint(self):
        self.checkpoint.write_text('sentinel')
        with self.assertRaises(MigrationRefused):
            self.run_import(dry_run=True)
        self.assertEqual(self.checkpoint.read_text(), 'sentinel')
        self.checkpoint.unlink()
        self.assertEqual(self.run_import(dry_run=True)['planned_count'], 2)
        self.assertFalse(self.checkpoint.exists())
        self.assertEqual(self.backend.documents, {})

    def test_interruption_after_write_resumes_without_duplicate(self):
        write = self.authority._write
        def interrupt(*args):
            write(*args)
            raise OSError('lost acknowledgment')
        with patch.object(self.authority, '_write', side_effect=interrupt):
            with self.assertRaises(OSError):
                self.run_import(batch_size=1)
        self.assertEqual(json.loads(self.checkpoint.read_text())['cursor'], 0)
        self.assertEqual(self.run_import(batch_size=1)['verified_count'], 2)
        self.assertEqual(self.backend.next_sequence, 2)

    def test_lost_ack_replays_with_a_fresh_nondeterministic_embedder(self):
        self.authority.embedder = ChangingEmbeddings()
        write = self.authority._write

        def interrupt(*args):
            write(*args)
            raise OSError('lost acknowledgment')

        with patch.object(self.authority, '_write', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'lost acknowledgment'):
                self.run_import()
        ident = deterministic_id('source-fixture-1', 'n', 'w', 'm1')
        vector = self.backend.documents[ident]['_source']['vector'][:]
        provider = ChangingEmbeddings()
        provider.calls = 1  # The next embedding would differ from the stored one.
        self.authority = OpenSearchAuthority(self.backend, provider, 'n', 'w')
        self.assertEqual(self.run_import(batch_size=1)['verified_count'], 2)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(self.backend.documents[ident]['_source']['vector'], vector)
        self.assertEqual(self.backend.next_sequence, 2)
        self.assertEqual(json.loads(self.checkpoint.read_text())['pending'], [])
        provider.failed = True
        self.assertEqual(self.run_import()['verified_count'], 2)

    def test_modified_vector_in_unacknowledged_batch_refuses_readback(self):
        self.authority.embedder = ChangingEmbeddings()
        write = self.authority._write

        def interrupt(*args):
            write(*args)
            raise OSError('lost acknowledgment')

        with patch.object(self.authority, '_write', side_effect=interrupt):
            with self.assertRaises(OSError):
                self.run_import()
        ident = deterministic_id('source-fixture-1', 'n', 'w', 'm1')
        self.backend.documents[ident]['_source']['vector'] = [.8, .6]
        self.authority.embedder.failed = True
        with self.assertRaisesRegex(MigrationRefused, 'readback mismatch'):
            self.run_import()
        self.assertEqual(self.backend.next_sequence, 1)
        self.assertEqual(json.loads(self.checkpoint.read_text())['cursor'], 0)

    def test_resume_checks_entire_pending_batch_before_filling_holes(self):
        with patch.object(self.authority, '_write', side_effect=OSError('create interrupted')):
            with self.assertRaisesRegex(OSError, 'create interrupted'):
                self.run_import()
        checkpoint = self.checkpoint.read_bytes()
        pending = json.loads(checkpoint)['pending']
        first, second = (deterministic_id('source-fixture-1', 'n', 'w', key) for key in ('m1', 'm2'))
        self.authority._write(second, pending[1])
        stored = self.backend.documents[second]['_source']
        original = stored['content']
        stored['content'] = 'divergent pending record'
        with patch.object(self.authority, '_write', wraps=self.authority._write) as resumed_write:
            with self.assertRaisesRegex(MigrationRefused, 'readback mismatch'):
                self.run_import()
            resumed_write.assert_not_called()
        self.assertEqual(self.checkpoint.read_bytes(), checkpoint)
        self.assertNotIn(first, self.backend.documents)

        stored['content'] = original
        self.authority.embedder.failed = True
        with patch.object(self.authority, '_write', wraps=self.authority._write) as resumed_write:
            self.assertEqual(self.run_import()['verified_count'], 2)
            resumed_write.assert_called_once_with(first, pending[0])
        self.assertEqual(self.backend.documents[first]['_source'], pending[0])
        self.assertEqual(stored, pending[1])

    def test_resume_reconciles_unprepared_suffix_before_filling_pending_hole(self):
        with patch.object(self.authority, '_write', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.run_import(batch_size=1)
        checkpoint = self.checkpoint.read_bytes()
        first, second = (deterministic_id('source-fixture-1', 'n', 'w', key) for key in ('m1', 'm2'))
        self.authority._write(second, json.loads(checkpoint)['pending'][0])
        with patch.object(self.authority, '_write', wraps=self.authority._write) as write:
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    with self.assertRaisesRegex(MigrationRefused, 'no prepared import row'):
                        self.run_import(batch_size=1, dry_run=dry_run)
                    write.assert_not_called()
                    self.assertNotIn(first, self.backend.documents)
                    self.assertEqual(self.checkpoint.read_bytes(), checkpoint)

    def test_resume_apply_refuses_hidden_unrelated_record_before_filling_pending_hole(self):
        write = self.authority._write

        def lose_ack(ident, row):
            write(ident, row)
            raise OSError('lost acknowledgment')

        with patch.object(self.authority, '_write', side_effect=lose_ack):
            with self.assertRaisesRegex(OSError, 'lost acknowledgment'):
                self.run_import()
        first, second = (deterministic_id('source-fixture-1', 'n', 'w', key) for key in ('m1', 'm2'))
        checkpoint = self.checkpoint.read_bytes()
        state = json.loads(checkpoint)
        self.assertEqual((state['cursor'], len(state['pending'])), (0, 2))
        self.assertEqual(set(self.backend.documents), {first})
        self.assertEqual(self.backend.documents[first]['_source'], state['pending'][0])

        unrelated = self.authority.remember('Unrelated native fact', 'native', category='fact')['id']
        self.backend.hidden = frozenset({unrelated})
        source = self.source.read_bytes()
        sequence = self.backend.next_sequence
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'n', 'w')
        with (patch.object(self.authority, '_write', wraps=self.authority._write) as resumed_write,
              patch.object(self.authority.embedder, 'embed', side_effect=AssertionError('no re-embedding'))):
            with self.assertRaisesRegex(MigrationRefused, 'destination count does not match reconciled import rows'):
                self.run_import()
            resumed_write.assert_not_called()
            self.assertFalse(self.backend.hidden)  # Apply checked inventory after refresh.
            self.assertEqual(self.backend.next_sequence, sequence)
            self.assertEqual(set(self.backend.documents), {first, unrelated})
            self.assertEqual(self.checkpoint.read_bytes(), checkpoint)
            self.assertEqual(self.source.read_bytes(), source)

            # Positive control: model removal of only the unrelated fixture row.
            del self.backend.documents[unrelated]
            report = self.run_import()
            self.assertEqual((report['status'], report['verified_count'], report['remote_count']), ('verified', 2, 2))
            resumed_write.assert_called_once_with(second, state['pending'][1])
        self.assertEqual(self.backend.documents[second]['_source'], state['pending'][1])
        self.assertEqual(self.source.read_bytes(), source)
        self.assertEqual(json.loads(self.checkpoint.read_bytes())['cursor'], 2)

    def test_resume_dry_run_reconciles_exact_pending_rows_and_holes(self):
        write = self.authority._write

        def interrupt(*args):
            write(*args)
            raise OSError('lost acknowledgment')

        with patch.object(self.authority, '_write', side_effect=interrupt):
            with self.assertRaises(OSError):
                self.run_import()
        checkpoint = self.checkpoint.read_bytes()
        self.authority.embedder.failed = True
        report = self.run_import(dry_run=True)
        self.assertEqual(report['destination_preflight'], 'planned_range_reconciled')
        self.assertEqual(report['reconciled_present_count'], 1)
        self.assertEqual(report['verified_count'], 0)
        self.assertEqual(self.backend.next_sequence, 1)
        self.assertEqual(self.checkpoint.read_bytes(), checkpoint)

    def test_resume_checks_committed_prefix_before_writing_pending_rows(self):
        write = self.authority._write

        def interrupt_second(ident, row):
            if self.backend.documents:
                raise OSError('second create interrupted')
            return write(ident, row)

        with patch.object(self.authority, '_write', side_effect=interrupt_second):
            with self.assertRaisesRegex(OSError, 'second create interrupted'):
                self.run_import(batch_size=1)
        checkpoint = self.checkpoint.read_bytes()
        state = json.loads(checkpoint)
        self.assertEqual(state['cursor'], 1)
        self.assertEqual(len(state['pending']), 1)
        ident, doc = next(iter(self.backend.documents.items()))
        original = doc['_source']['content']
        doc['_source']['content'] = 'changed after checkpoint'

        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'n', 'w')
        with patch.object(self.authority, '_write', wraps=self.authority._write) as resumed_write:
            with self.assertRaisesRegex(MigrationRefused, 'readback mismatch'):
                self.run_import()
            resumed_write.assert_not_called()
        self.assertEqual(self.checkpoint.read_bytes(), checkpoint)
        self.assertEqual(list(self.backend.documents), [ident])

        doc['_source']['content'] = original
        report = self.run_import()
        self.assertEqual(report['source_digest'], state['source_digest'])
        self.assertEqual(report['destination'], state['destination'])
        self.assertEqual(report['verified_count'], 2)

    def test_modified_destination_refuses_exact_readback(self):
        self.run_import()
        ident = deterministic_id('source-fixture-1', 'n', 'w', 'm1')
        self.backend.documents[ident]['_source']['vector'] = [0., 1.]
        with self.assertRaisesRegex(MigrationRefused, 'readback mismatch'):
            self.run_import()

    def test_fresh_import_refuses_unrelated_native_record_before_side_effects(self):
        native = self.authority.remember('Unrelated native fact', 'native', category='fact')
        before = self.source.read_bytes()
        sequence = self.backend.next_sequence
        with patch.object(self.authority.embedder, 'embed', wraps=self.authority.embedder.embed) as embed:
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    with self.assertRaisesRegex(MigrationRefused, 'destination must be empty'):
                        self.run_import(dry_run=dry_run, batch_size=1)
                    self.assertEqual(set(self.backend.documents), {native['id']})
                    self.assertEqual(self.backend.next_sequence, sequence)
                    self.assertFalse(self.checkpoint.exists())
                    self.assertEqual(self.source.read_bytes(), before)
            embed.assert_not_called()

    def test_fresh_import_handles_count_visibility_lag(self):
        native = self.authority.remember('Unrelated native fact', 'native', category='fact')
        self.backend.hidden = frozenset({native['id']})
        before = self.source.read_bytes()
        with (patch.object(self.backend, '_request', wraps=self.backend._request) as request,
              patch.object(self.authority.embedder, 'embed', wraps=self.authority.embedder.embed) as embed):
            dry = self.run_import(dry_run=True)
            self.assertEqual(dry['destination_preflight'], 'search_visible_empty_only')
            self.assertTrue(all(call.args[0] == 'GET' for call in request.call_args_list))
            self.assertEqual(self.backend.hidden, {native['id']})
            with self.assertRaisesRegex(MigrationRefused, 'destination must be empty'):
                self.run_import()
            refreshes = [call.args for call in request.call_args_list if call.args[1] == '/_refresh']
            self.assertEqual(refreshes, [('POST', '/_refresh')])
            embed.assert_not_called()
        self.assertEqual(set(self.backend.documents), {native['id']})
        self.assertEqual(self.backend.next_sequence, 1)
        self.assertFalse(self.checkpoint.exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_destination_preflight_requires_complete_exact_primary_search(self):
        request = self.backend._request
        valid = {'timed_out': False, '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                 'hits': {'total': {'value': 0, 'relation': 'eq'}, 'hits': []}}
        for reply in ({**valid, 'timed_out': True}, {**valid, 'terminated_early': True},
                      {**valid, 'hits': {'total': {'value': 0, 'relation': 'gte'}, 'hits': []}},
                      {**valid, 'hits': {'total': {'value': 0, 'relation': 'eq'}, 'hits': [{}]}}):
            with self.subTest(reply=reply):
                def respond(method, path, body=None, **kwargs):
                    if path == _PREFLIGHT:
                        self.assertEqual(method, 'GET')
                        self.assertEqual(body, _EXACT_COUNT)
                        return reply
                    return request(method, path, body, **kwargs)

                with patch.object(self.backend, '_request', side_effect=respond):
                    with self.assertRaisesRegex(MigrationRefused, 'authority count was incomplete'):
                        self.run_import(dry_run=True)
                self.assertFalse(self.checkpoint.exists())
                self.assertEqual(self.backend.documents, {})

    def test_malformed_preflight_envelopes_fail_closed(self):
        request = self.backend._request
        for route, dry_run in ((_PREFLIGHT, True), ('/_refresh', False)):
            valid = request('GET' if dry_run else 'POST', route, _EXACT_COUNT if dry_run else None)
            shards = valid['_shards']
            assert isinstance(shards, dict)
            cases = [None, {}, {**valid, '_shards': []}, {**valid, 'error': {}},
                     {**valid, '_shards': {**shards, 'failures': [{}]}}]
            for key, values in [('total', (True, 1.0, 0, -1)), ('successful', (True, 1.0, 0, 2)),
                                ('failed', (False, 0.0, 1)), ('skipped', (False, 0.0, 1))]:
                cases.extend({**valid, '_shards': {**shards, key: value}} for value in values)
                if key != 'skipped' or dry_run:
                    cases.append({**valid, '_shards': {k: v for k, v in shards.items() if k != key}})
            if dry_run:
                cases.extend({**valid, 'hits': {'total': {'value': value, 'relation': 'eq'}, 'hits': []}}
                             for value in (None, False, 0.0, -1))
            for envelope in cases:
                with self.subTest(route=route, envelope=envelope):
                    def respond(method, path, *args, envelope=envelope, route=route, **kwargs):
                        return envelope if path == route else request(method, path, *args, **kwargs)

                    with patch.object(self.backend, '_request', side_effect=respond):
                        with self.assertRaisesRegex(MigrationRefused, 'authority (count|refresh) was incomplete'):
                            self.run_import(dry_run=dry_run)
                    self.assertFalse(self.checkpoint.exists())
                    self.assertEqual(self.backend.documents, {})

    def test_missing_checkpoint_cannot_adopt_existing_destination(self):
        self.run_import()
        self.checkpoint.unlink()
        self.authority.embedder.failed = True
        with self.assertRaisesRegex(MigrationRefused, 'destination must be empty'):
            self.run_import()
        self.assertEqual(self.backend.next_sequence, 2)
        self.assertFalse(self.checkpoint.exists())

    def test_legacy_checkpoint_fails_closed(self):
        self.run_import()
        state = json.loads(self.checkpoint.read_text())
        state['format'] = 'palimpsest-sqlite-opensearch-current-v1'
        state['destination']['contract'] = 'authority-current-fact-v1'
        del state['digests'], state['pending']
        self.checkpoint.write_text(json.dumps(state))
        with self.assertRaisesRegex(MigrationRefused, 'migration checkpoint'):
            self.run_import()
        self.assertEqual(self.backend.next_sequence, 2)

    def test_source_readback_refuses_change_during_import(self):
        with closing(sqlite3.connect(self.source, isolation_level=None)) as db:
            db.execute('PRAGMA journal_mode=WAL').fetchone()
        write = self.authority._write

        def change_source(*args):
            write(*args)
            with closing(sqlite3.connect(self.source, isolation_level=None)) as db:
                db.execute("UPDATE memories SET content = 'new fact' WHERE id = 'm1'")

        with patch.object(self.authority, '_write', side_effect=change_source):
            with self.assertRaisesRegex(MigrationRefused, 'SQLite source changed'):
                self.run_import()
        with self.assertRaisesRegex(MigrationRefused, 'migration checkpoint'):
            self.run_import()

    def test_unsupported_history_refused_before_writes(self):
        with closing(sqlite3.connect(self.source, isolation_level=None)) as db:
            db.execute('CREATE TABLE correction_events(id TEXT)')
            db.execute("INSERT INTO correction_events VALUES ('1')")
        with self.assertRaises(MigrationRefused):
            self.run_import()
        self.assertEqual(self.backend.documents, {})
        self.assertFalse(self.checkpoint.exists())

    def test_checkpoint_cannot_overwrite_source(self):
        before = self.source.read_bytes()
        sidecar = Path(str(self.source) + '-wal')
        with self.assertRaises(MigrationRefused):
            import_current_records(self.source, self.authority, checkpoint_path=sidecar)
        self.assertFalse(sidecar.exists())
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.backend.documents, {})

    def test_changed_destination_identity_rejected(self):
        self.run_import()
        self.backend.index_uuid = 'index-b'
        new_authority = OpenSearchAuthority(self.backend, Embeddings(), 'n', 'w')
        with self.assertRaises(MigrationRefused):
            import_current_records(self.source, new_authority, checkpoint_path=self.checkpoint)
