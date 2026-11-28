"""Request-scoped validated read session: one pinned snapshot per request.

Every read of a dispatched request queries the exact snapshot in which the
schema was validated. A commit by any connection or process after that
validation (data, DDL, schema metadata) cannot enter the in-flight request and
is validated by the next one; multi-statement reads are mutually consistent;
outputs equal the fresh-connection path; nothing idles between requests.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from evaluation.load import _mixed_content, MIXED_QUERIES
from evaluation.offline import ACTOR, OTHER, fixture_service, isolated_environment, remember
from palimpsest import schema
from palimpsest.schema import SchemaCompatibilityError
from palimpsest.store import Store

COUNT_ENTITIES = 'SELECT COUNT(*) FROM entities'


def external_commit(path, sql, *params):
    """Commit from a separate connection in this process (a different SQLite connection)."""
    db = sqlite3.connect(path, isolation_level=None, timeout=2)
    try:
        db.execute(sql, params)
    finally:
        db.close()


def out_of_process_commit(path, sql):
    """Commit from a separate OS process; the result is observed via SQLite only."""
    subprocess.run([sys.executable, '-c',
                    'import sqlite3, sys\n'
                    'db = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=5)\n'
                    'db.execute(sys.argv[2])\n'
                    'db.close()\n', path, sql], check=True, timeout=60)


def ids(result):
    return [r['id'] for r in result['results']]


class ReadSessionTests(unittest.TestCase):
    def setUp(self):
        env = isolated_environment()
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        fixture = fixture_service()
        self.service = fixture.__enter__()
        self.addCleanup(fixture.__exit__, None, None, None)
        self.store = self.service.store
        self.rows = [remember(self.service, _mixed_content(i, 2048), visibility='workspace')
                     for i in range(40)]
        self.rows.append(remember(self.service, _mixed_content(0, 512), visibility='private'))

    def use_wal(self):
        # Production runs WAL: writers commit while a read snapshot is pinned.
        db = sqlite3.connect(self.store._path, isolation_level=None)
        try:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
        finally:
            db.close()

    def dispatch(self, operation, query, principal=ACTOR, **args):
        return self.service.dispatch(operation, dict(query=query, limit=5, **args), principal=principal)

    def without_session(self, fn):
        with patch.object(Store, 'read_session', lambda store: nullcontext()):
            return fn()

    def counted(self, fn):
        calls = []
        original = schema.validate
        def counting(db, **kwargs):
            calls.append(1)
            return original(db, **kwargs)
        with patch.object(schema, 'validate', counting):
            result = fn()
        return result, len(calls)

    def hooked(self, side_effect, fn):
        """Run side_effect once, right after the request's first validation and before its queries."""
        fired = []
        original = schema.validate
        def validating(db, **kwargs):
            status = original(db, **kwargs)
            if not fired:
                fired.append(1)
                side_effect()
            return status
        with patch.object(schema, 'validate', validating):
            result = fn()
        self.assertEqual(len(fired), 1)
        return result

    def test_dispatch_outputs_equal_fresh_connection_path(self):
        for operation in ('search_hybrid', 'search'):
            for principal in (ACTOR, OTHER):
                for query in MIXED_QUERIES:
                    with self.subTest(operation=operation, query=query, principal=principal.agent):
                        expected = self.without_session(lambda: self.dispatch(operation, query, principal))
                        actual = self.dispatch(operation, query, principal)
                        self.assertEqual(actual, expected)
                        again = self.dispatch(operation, query, principal)
                        self.assertEqual(again, expected)
        private = self.rows[-1]['id']
        self.assertIn(private, ids(self.dispatch('search', MIXED_QUERIES[0])))
        self.assertNotIn(private, ids(self.dispatch('search', MIXED_QUERIES[0], OTHER)))

    def test_request_validates_its_snapshot_once_plus_the_explicit_check(self):
        _, fresh = self.counted(lambda: self.without_session(lambda: self.dispatch('search_hybrid', MIXED_QUERIES[0])))
        _, in_session = self.counted(lambda: self.dispatch('search_hybrid', MIXED_QUERIES[0]))
        # Session start validates inside the pinned snapshot; Service.dispatch's
        # explicit schema_status() check re-validates the same snapshot.
        self.assertGreater(fresh, 5, fresh)
        self.assertEqual(in_session, 2)
        # Outside a session every read connection is validated, as before.
        _, direct = self.counted(lambda: self.store.search(MIXED_QUERIES[0], limit=5, principal=ACTOR))
        self.assertGreaterEqual(direct, 1)
        with self.store.read_session():
            _, inner = self.counted(lambda: self.store.search(MIXED_QUERIES[0], limit=5, principal=ACTOR))
        self.assertEqual(inner, 0)

    def test_data_commit_racing_validation_cannot_enter_the_request(self):
        self.use_wal()
        baseline = self.dispatch('search', MIXED_QUERIES[1])
        target = ids(baseline)[0]
        hide = lambda: external_commit(
            self.store._path, "UPDATE memories SET visibility='private', owner_agent=?, owner_deployment=? WHERE id=?",
            OTHER.agent, OTHER.deployment, target)
        racing = self.hooked(hide, lambda: self.dispatch('search', MIXED_QUERIES[1]))
        # The request read the snapshot it validated; the racing commit is not in it.
        self.assertEqual(racing, baseline)
        # The next request validates a new snapshot and sees the commit.
        self.assertNotIn(target, ids(self.dispatch('search', MIXED_QUERIES[1])))

    def test_ddl_racing_validation_is_invisible_then_refused(self):
        self.use_wal()
        baseline = self.dispatch('search', MIXED_QUERIES[0])
        # 'canaries' is read at the end of every search: an unpinned request
        # would query a table that no longer exists in the committed schema.
        drop = lambda: external_commit(self.store._path, 'DROP TABLE canaries')
        racing = self.hooked(drop, lambda: self.dispatch('search', MIXED_QUERIES[0]))
        self.assertEqual(racing, baseline)
        with self.assertRaises(SchemaCompatibilityError):
            self.dispatch('search', MIXED_QUERIES[0])
        with self.assertRaises(SchemaCompatibilityError):
            self.store.schema_status()

    def test_schema_metadata_commit_racing_validation_is_invisible_then_refused(self):
        self.use_wal()
        baseline = self.dispatch('search_hybrid', MIXED_QUERIES[2])
        tamper = lambda: external_commit(
            self.store._path, "UPDATE schema_meta SET value='tampered' WHERE key='migration_id'")
        racing = self.hooked(tamper, lambda: self.dispatch('search_hybrid', MIXED_QUERIES[2]))
        self.assertEqual(racing, baseline)
        with self.assertRaises(SchemaCompatibilityError):
            self.dispatch('search_hybrid', MIXED_QUERIES[2])
        # Dropping a ledger trigger is refused the same way.
        external_commit(self.store._path, "UPDATE schema_meta SET value='p2-operations-reliability-1' WHERE key='migration_id'")
        self.dispatch('search_hybrid', MIXED_QUERIES[2])
        external_commit(self.store._path, 'DROP TRIGGER IF EXISTS ' + next(iter(schema.TRIGGERS)))
        with self.assertRaises(SchemaCompatibilityError):
            self.dispatch('search_hybrid', MIXED_QUERIES[2])

    def test_replaced_file_is_refused(self):
        self.dispatch('search', MIXED_QUERIES[0])
        incompatible = self.store._path + '.incompatible'
        sqlite3.connect(incompatible).close()
        os.replace(incompatible, self.store._path)
        with self.assertRaises(SchemaCompatibilityError):
            self.dispatch('search', MIXED_QUERIES[0])
        with self.assertRaises(SchemaCompatibilityError):
            self.store.schema_status()

    def test_reads_within_a_session_share_one_snapshot(self):
        self.use_wal()
        with self.store.read_session():
            with self.store._connection() as db:
                self.assertTrue(db.in_transaction)
                before = db.execute(COUNT_ENTITIES).fetchone()[0]
            out_of_process_commit(self.store._path, "INSERT INTO entities(name) VALUES('session-probe')")
            with self.store._connection() as again:
                self.assertIs(again, db)
                self.assertEqual(again.execute(COUNT_ENTITIES).fetchone()[0], before)
                with self.store._connection() as nested:
                    self.assertIs(nested, db)
        with self.store._connection() as fresh:
            self.assertIsNot(fresh, db)
            self.assertEqual(fresh.execute(COUNT_ENTITIES).fetchone()[0], before + 1)

    def test_rollback_journal_snapshot_is_pinned_too(self):
        # Without WAL the pinned snapshot holds SQLite's shared lock: a racing
        # writer is refused rather than able to change what the request reads.
        with self.store.read_session():
            with self.store._connection() as db:
                before = db.execute(COUNT_ENTITIES).fetchone()[0]
            writer = sqlite3.connect(self.store._path, isolation_level=None, timeout=0)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    writer.execute("INSERT INTO entities(name) VALUES('blocked')")
            finally:
                writer.close()
            with self.store._connection() as db:
                self.assertEqual(db.execute(COUNT_ENTITIES).fetchone()[0], before)

    def test_write_ends_the_session_and_later_reads_see_the_commit(self):
        with self.store.read_session():
            with self.store._connection() as db:
                before = db.execute(COUNT_ENTITIES).fetchone()[0]
            with self.store.transaction() as writer:
                self.assertIsNot(writer, db)
                writer.execute("INSERT INTO entities(name) VALUES('after-write')")
            self.assertIsNone(self.store._read_session_state.db)
            with self.store._connection() as after:
                self.assertIsNot(after, db)
                self.assertFalse(after.in_transaction)
                self.assertEqual(after.execute(COUNT_ENTITIES).fetchone()[0], before + 1)
        self.assertIsNone(self.store._read_session_state.db)
        remember(self.service, _mixed_content(41, 1024), visibility='workspace')
        self.assertTrue(self.dispatch('search', MIXED_QUERIES[0])['results'])

    def test_nested_sessions_threads_failures_and_budgets(self):
        state = self.store._read_session_state
        with self.store.read_session():
            with self.store._connection() as outer:
                with self.store._connection() as inner:
                    self.assertIs(outer, inner)
            with self.store.read_session():
                with self.store._connection() as again:
                    self.assertIs(again, outer)
            def other_thread():
                with self.store._connection() as db:
                    return id(db), db.in_transaction
            with ThreadPoolExecutor(max_workers=1) as pool:
                other_id, other_in_transaction = pool.submit(other_thread).result()
            self.assertNotEqual(other_id, id(outer))
            self.assertFalse(other_in_transaction)
            with self.store._connection() as db:
                db.execute('SELECT COUNT(*) FROM memories').fetchone()
                db.set_progress_handler(lambda: 1, 2000)
            with self.store._connection() as db:
                self.assertIs(db, outer)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM memories WHERE content LIKE ?', ('%Mira%',)).fetchone()[0],
                                 len(self.rows))
            with self.assertRaises(RuntimeError):
                with self.store._connection() as db:
                    raise RuntimeError('caller failure')
            self.assertIsNone(state.db)
            with self.store._connection() as replacement:
                self.assertIsNot(replacement, outer)
                self.assertFalse(replacement.in_transaction)
        with self.store.read_session():
            with self.store._connection() as db:
                db.execute('COMMIT')  # the caller ended the validated snapshot
            self.assertIsNone(state.db)
            with self.store._connection() as db:
                self.assertFalse(db.in_transaction)
        self.assertIsNone(state.db)
        expected = {q: self.dispatch('search', q) for q in MIXED_QUERIES}
        with ThreadPoolExecutor(max_workers=3) as pool:
            for query, rows in zip(list(MIXED_QUERIES) * 3,
                                   pool.map(lambda q: self.dispatch('search', q), list(MIXED_QUERIES) * 3)):
                self.assertEqual(rows, expected[query])
        self.assertIsNone(state.db)

    def test_read_only_store_session_and_out_of_process_commit(self):
        self.use_wal()
        copy = self.store._path + '.ro'
        shutil.copyfile(self.store._path, copy)
        ro = Store(copy, namespace=self.store.namespace, workspace=self.store.workspace, read_only=True,
                   freshness_policy={'version': 'evaluation-no-age-policy-v1', 'rules': []})
        expected = self.store.search(MIXED_QUERIES[0], limit=5, principal=ACTOR)
        self.assertEqual(ro.search(MIXED_QUERIES[0], limit=5, principal=ACTOR), expected)
        with ro.read_session():
            self.assertEqual(ro.search(MIXED_QUERIES[0], limit=5, principal=ACTOR), expected)
            with ro._connection() as db:
                self.assertTrue(db.in_transaction)
                before = db.execute(COUNT_ENTITIES).fetchone()[0]
            out_of_process_commit(copy, "INSERT INTO entities(name) VALUES('ro-probe')")
            with ro._connection() as db:
                self.assertEqual(db.execute(COUNT_ENTITIES).fetchone()[0], before)
            with self.assertRaises(PermissionError):
                with ro._connection(write=True):
                    pass
            self.assertIsNotNone(ro._read_session_state.db)
        with ro._connection() as db:
            self.assertEqual(db.execute(COUNT_ENTITIES).fetchone()[0], before + 1)
        self.assertIsNone(ro._read_session_state.db)


if __name__ == '__main__':
    unittest.main()
