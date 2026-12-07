import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from palimpsest import recovery_drill
from palimpsest.improvements import (
    _REVISION_REFERENCE_CANDIDATES,
    _REVISION_REFERENCE_CAP,
    MemoryImprovements,
)
from palimpsest.research import ResearchLayer
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class SQLiteEvidenceAttestationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'evidence.db'
        self.store = Store(self.path, namespace='test', workspace='owner')
        self.evidence = MemoryImprovements(self.store)
        self.memory = remember_verified(self.store, 'first revision', 'note')['id']

    def attest(self, content, *memory_ids):
        row = self.evidence._append_evidence(
            content, 'note', memory_ids=memory_ids, _attest_revisions=True,
        )
        assert row is not None
        return row['id']

    def test_new_links_only_and_exact_revision_survives_reopen(self):
        legacy = self.evidence.evidence_append('legacy', 'note', memory_ids=[self.memory])
        assert legacy is not None
        self.assertIsNone(self.evidence._read_evidence_attestation(legacy['id'], self.memory))
        self.assertEqual(self.attest('legacy', self.memory), legacy['id'])
        self.assertIsNone(self.evidence._read_evidence_attestation(legacy['id'], self.memory))
        bound = self.attest('new', self.memory)
        successor = self.store.correct(self.memory, 'second revision', 'note')['id']
        reopened = MemoryImprovements(Store(self.path, namespace='test', workspace='owner'))
        expected = hashlib.sha256(b'first revision').hexdigest()
        read = reopened._read_evidence_attestation
        self.assertEqual(read(bound, self.memory), expected)
        self.assertIsNone(read(bound, successor))
        self.assertIsNone(read(bound, self.memory, 'contradicts'))
        self.assertIsNone(read(legacy['id'], self.memory))
        for namespace, workspace in [('test', 'other'), ('other', 'owner')]:
            foreign = MemoryImprovements(Store(self.path, namespace=namespace, workspace=workspace))
            self.assertIsNone(foreign._read_evidence_attestation(bound, self.memory))
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute('SELECT * FROM evidence_revision_attestations').fetchall()
        self.assertEqual(rows, [(bound, self.memory, 'supports', expected)])
        public = next(row for row in reopened.evidence_list() if row['id'] == bound)
        self.assertEqual(public['memory_links'], [{'memory_id': self.memory, 'relation': 'supports'}])
        self.assertNotIn(expected, str(public))

    def test_discovery_is_exact_scoped_and_migrates_existing_receipts(self):
        digest = hashlib.sha256(b'first revision').hexdigest()
        self.evidence.evidence_append('legacy', 'note', memory_ids=[self.memory])
        self.assertEqual(self.evidence._discover_revision_evidence(self.memory, content_sha256=digest), ())
        bound = self.attest('private evidence payload', self.memory)
        successor = self.store.correct(self.memory, 'second revision', 'note')['id']
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DROP INDEX evidence_attestation_revision')
        reopened = MemoryImprovements(Store(self.path, namespace='test', workspace='owner'))
        discover = reopened._discover_revision_evidence
        self.assertEqual(discover(self.memory, content_sha256=digest), ((bound, 'supports'),))
        self.assertEqual(discover(successor, content_sha256=digest), ())
        self.assertEqual(discover(self.memory, content_sha256=hashlib.sha256(b'second revision').hexdigest()), ())
        for namespace, workspace in [('test', 'other'), ('other', 'owner')]:
            foreign = MemoryImprovements(Store(self.path, namespace=namespace, workspace=workspace))
            self.assertEqual(foreign._discover_revision_evidence(self.memory, content_sha256=digest), ())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE evidence_revision_attestations SET content_sha256=? WHERE evidence_id=?',
                       ('0' * 64, bound))
        self.assertEqual(discover(self.memory, content_sha256=digest), ())
        self.assertEqual(discover(self.memory, content_sha256='0' * 64), ())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE evidence_revision_attestations SET content_sha256=? WHERE evidence_id=?',
                       (digest, bound))
            db.execute('UPDATE immutable_evidence SET workspace=? WHERE id=?', ('other', bound))
        self.assertEqual(discover(self.memory, content_sha256=digest), ())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE immutable_evidence SET workspace=? WHERE id=?', ('owner', bound))
            db.execute('DELETE FROM evidence_memory_links WHERE evidence_id=?', (bound,))
        self.assertEqual(discover(self.memory, content_sha256=digest), ())

    def test_discovery_reads_revision_and_candidates_in_one_snapshot(self):
        bound = self.attest('snapshot evidence', self.memory)
        digest = hashlib.sha256(b'first revision').hexdigest()
        open_connection = self.store._open_connection
        committed = []

        def trace(statement):
            if 'FROM evidence_revision_attestations INDEXED BY' not in statement or committed:
                return
            with closing(sqlite3.connect(self.path, timeout=1)) as writer, writer:
                writer.execute('DELETE FROM evidence_memory_links WHERE evidence_id=?', (bound,))
            committed.append(bound)

        def traced_connection():
            db = open_connection()
            db.set_trace_callback(trace)
            return db

        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        discover = self.evidence._discover_revision_evidence
        with patch.object(self.store, '_open_connection', side_effect=traced_connection):
            result = discover(self.memory, content_sha256=digest)
        self.assertEqual(committed, [bound])
        self.assertEqual(result, ((bound, 'supports'),))
        self.assertEqual(discover(self.memory, content_sha256=digest), ())

    def test_discovery_uses_ordered_covering_index_and_withholds_overflow(self):
        digest = hashlib.sha256(b'first revision').hexdigest()
        refs = tuple(sorted((self.attest(f'evidence {i}', self.memory), 'supports')
                            for i in range(_REVISION_REFERENCE_CAP)))
        discover = self.evidence._discover_revision_evidence
        self.assertEqual(discover(self.memory, content_sha256=digest), refs)
        self.attest('overflow', self.memory)
        with self.store._connection() as db:
            params = (self.memory, digest, _REVISION_REFERENCE_CAP + 1)
            plan = [row[3] for row in db.execute('EXPLAIN QUERY PLAN ' + _REVISION_REFERENCE_CANDIDATES, params)]
            self.assertEqual(len(plan), 1)
            self.assertIn('SEARCH', plan[0])
            self.assertIn('COVERING INDEX evidence_attestation_revision', plan[0])
            self.assertIn('memory_id=? AND content_sha256=?', plan[0])
        self.assertEqual(discover(self.memory, content_sha256=digest), ())

    def test_append_rolls_back_and_joins_owning_transaction(self):
        with self.store.transaction():
            with self.assertRaisesRegex(ValueError, 'memory not available'):
                self.attest('partial', self.memory, 'missing')
            self.assertEqual(self.evidence.evidence_list(), [])
        with self.assertRaisesRegex(RuntimeError, 'abort'):
            with self.store.transaction():
                fresh = self.store.remember('uncommitted revision', 'note')['id']
                bound = self.attest('rolled back', fresh)
                self.assertIsNotNone(self.evidence._read_evidence_attestation(bound, fresh))
                with closing(sqlite3.connect(self.path)) as outside:
                    self.assertEqual(outside.execute('SELECT id FROM immutable_evidence').fetchall(), [])
                raise RuntimeError('abort')
        self.assertIsNone(self.evidence._read_evidence_attestation(bound, fresh))
        self.assertEqual(self.evidence.evidence_list(), [])

    def test_opt_in_rejects_superseded_target_and_bounds_batch(self):
        self.store.correct(self.memory, 'second revision', 'note')
        with self.assertRaisesRegex(ValueError, 'active revision'):
            self.attest('old target', self.memory)
        with self.assertRaisesRegex(ValueError, 'at most 100'):
            self.attest('oversized', *([self.memory] * 101))
        self.assertEqual(self.evidence.evidence_list(), [])
        legacy = self.evidence.evidence_append('legacy', 'note', memory_ids=[self.memory])
        self.assertEqual(len(legacy['memory_links']), 1)

    def test_expired_revision_cannot_gain_a_new_attested_link(self):
        expiry = '2000-01-01T00:00:00Z'
        ResearchLayer(self.store).set_retention(self.memory, expiry)
        with self.assertRaisesRegex(ValueError, 'retained active revision'):
            self.attest('expired target', self.memory)
        self.assertEqual(self.evidence.evidence_list(), [])
        preview = self.store.retention_preview(expiry)
        self.assertEqual(preview['reasons'].get('retained_material', 0), 0)

    def test_retained_receipts_are_withheld_after_expiry_and_forget(self):
        expired = self.attest('retention evidence', self.memory)
        forgotten = remember_verified(self.store, 'forgotten revision', 'note')['id']
        forgotten_evidence = self.attest('forget evidence', forgotten)
        read = self.evidence._read_evidence_attestation
        expiry = '2000-01-01T00:00:00Z'
        discover = self.evidence._discover_revision_evidence
        digest = hashlib.sha256(b'first revision').hexdigest()
        forgotten_digest = hashlib.sha256(b'forgotten revision').hexdigest()
        self.assertEqual(discover(self.memory, content_sha256=digest), ((expired, 'supports'),))
        self.assertEqual(discover(forgotten, content_sha256=forgotten_digest), ((forgotten_evidence, 'supports'),))
        with self.subTest('invalid expiry'):
            with self.store._connection(write=True) as db:
                db.execute('INSERT INTO retention(fact_id,expires_at) VALUES(?,?)', (self.memory, 'invalid'))
            self.assertEqual(discover(self.memory, content_sha256=digest), ())
        ResearchLayer(self.store).set_retention(self.memory, expiry)
        self.store.forget(forgotten)
        with self.subTest('expired before purge'):
            self.assertIsNone(read(expired, self.memory))
            self.assertEqual(discover(self.memory, content_sha256=digest), ())
        with self.subTest('forgotten'):
            self.assertIsNone(read(forgotten_evidence, forgotten))
            self.assertEqual(discover(forgotten, content_sha256=forgotten_digest), ())
        preview = self.store.retention_preview(expiry)
        result = self.store.retention_execute(
            expiry, preview['policy_version'], preview['preview_hash'], True, 'test-purge',
        )
        counts = result['counts']
        assert isinstance(counts, dict)
        self.assertEqual(counts['local_payloads_purged'], 0)
        self.assertEqual(preview['reasons']['retained_material'], 1)
        self.assertEqual(self.store.inspect(self.memory)['content'], 'first revision')
        self.assertIsNone(read(expired, self.memory))
        with closing(sqlite3.connect(self.path)) as db:
            receipts = db.execute('SELECT evidence_id FROM evidence_revision_attestations').fetchall()
        self.assertCountEqual(receipts, [(expired,), (forgotten_evidence,)])

    def test_recovery_refuses_same_count_attestation_change(self):
        bound = self.attest('evidence to restore', self.memory)
        with closing(sqlite3.connect(self.path)) as db:
            database_id = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
        backup = self.path.with_name('backup.db')
        receipt = self.path.with_name('backup.json')
        restored = self.path.with_name('restored.db')
        recovery_drill.backup(self.path, backup, receipt, expected_database_id=database_id)
        original_copy = recovery_drill._copy

        def replace_digest_after_copy(source, destination, check):
            original_copy(source, destination, check)
            with closing(sqlite3.connect(destination)) as db, db:
                result = db.execute('UPDATE evidence_revision_attestations SET content_sha256=? WHERE evidence_id=?',
                                    ('0' * 64, bound))
                self.assertEqual(result.rowcount, 1)

        with patch.object(recovery_drill, '_copy', side_effect=replace_digest_after_copy):
            with self.assertRaisesRegex(ValueError, 'restore snapshot counts/revisions mismatch'):
                recovery_drill.restore_drill(backup, restored, receipt, expected_database_id=database_id)
        self.assertFalse(restored.exists())
        recovery_drill.restore_drill(backup, restored, receipt, expected_database_id=database_id)
        reopened = MemoryImprovements(Store(restored, namespace='test', workspace='owner'))
        self.assertEqual(reopened._read_evidence_attestation(bound, self.memory),
                         hashlib.sha256(b'first revision').hexdigest())
