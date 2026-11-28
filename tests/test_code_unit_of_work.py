import sqlite3
import tempfile
import time
from pathlib import Path
import unittest
from palimpsest.store import Store
from palimpsest.code_index import CodeIndex

class CodeUnitOfWorkTests(unittest.TestCase):
    def test_ordinary_store_transaction_keeps_default_busy_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'db')
            with store.unit_of_work() as db:
                self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0], 30000)

    def test_caught_failed_nested_deadline_does_not_poison_outer_transaction(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'db')
            with store.unit_of_work() as db:
                db.execute('CREATE TABLE deadline_probe(value TEXT)')

            with store.transaction() as db:
                with self.assertRaisesRegex(ValueError, 'nested failure'):
                    with store.unit_of_work(deadline=time.monotonic() - 1) as nested:
                        nested.execute("INSERT INTO deadline_probe VALUES('nested')")
                        raise ValueError('nested failure')
                db.execute("INSERT INTO deadline_probe VALUES('outer')")

            with store.read_connection() as db:
                rows = [row[0] for row in db.execute(
                    'SELECT value FROM deadline_probe ORDER BY rowid'
                )]
            self.assertEqual(rows, ['outer'])
            self.assertFalse(hasattr(store._transaction_state, 'deadline'))
            self.assertFalse(hasattr(store._transaction_state, 'connection'))

    def test_successful_nested_deadline_still_bounds_outer_commit(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'db')
            with store.unit_of_work() as db:
                db.execute('CREATE TABLE deadline_probe(value TEXT)')

            deadline = time.monotonic() + 0.03
            with self.assertRaisesRegex(sqlite3.OperationalError, 'database is locked'):
                with store.transaction() as db:
                    with store.unit_of_work(deadline=deadline) as nested:
                        nested.execute("INSERT INTO deadline_probe VALUES('nested')")
                    time.sleep(0.06)

            with store.read_connection() as db:
                self.assertEqual(db.execute(
                    'SELECT COUNT(*) FROM deadline_probe'
                ).fetchone()[0], 0)
            self.assertFalse(hasattr(store._transaction_state, 'deadline'))
            self.assertFalse(hasattr(store._transaction_state, 'connection'))

    def test_code_write_rolls_back_with_outer_store_transaction(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db');index=CodeIndex(store)
            with self.assertRaisesRegex(RuntimeError,'rollback'):
                with store.transaction():
                    with index._conn() as db:
                        db.execute("INSERT INTO code_repositories(path,name,revision) VALUES('synthetic','fixture','v1')")
                    raise RuntimeError('rollback')
            with store._connection() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM code_repositories').fetchone()[0],0,'code transaction escaped outer rollback')
    def test_code_schema_initialization_never_commits_outer_memory_write(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db');CodeIndex(store)
            with self.assertRaisesRegex(RuntimeError,'rollback'):
                with store.transaction():
                    store.remember('Cedar synthetic fixture','test')
                    CodeIndex(store)
                    raise RuntimeError('rollback')
            self.assertEqual(store.list_facts(),[])
    def test_public_unit_of_work_joins_and_preserves_savepoint_rollback(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db')
            self.assertTrue(callable(getattr(store,'unit_of_work',None)))
            with store.unit_of_work() as outer:
                with self.assertRaises(ValueError):
                    with store.unit_of_work() as inner:
                        self.assertIs(inner,outer)
                        store.remember('Should rollback','test')
                        raise ValueError('nested rollback')
                self.assertEqual(store.list_facts(),[])
                self.assertGreater(outer.execute('PRAGMA busy_timeout').fetchone()[0],0)
            self.assertEqual(store.list_facts(),[])
    def test_store_clock_keeps_single_implementation_with_optional_connection(self):
        import ast
        node=next(n for n in ast.parse(Path(__import__('palimpsest.store',fromlist=['x']).__file__).read_text()).body if isinstance(n,ast.ClassDef) and n.name=='Store')
        self.assertEqual(sum(isinstance(n,ast.FunctionDef) and n.name=='_now' for n in node.body),1)


    def test_schema_statements_preserve_quoted_semicolons_and_outer_rollback(self):
        from palimpsest.storage import execute_schema_script
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db')
            with self.assertRaisesRegex(RuntimeError,'rollback'):
                with store.unit_of_work() as db:
                    execute_schema_script(db,"CREATE TABLE fixture(x TEXT); INSERT INTO fixture VALUES('a;b'); CREATE TRIGGER fixture_tr AFTER INSERT ON fixture BEGIN INSERT INTO fixture VALUES('trigger'); END;")
                    self.assertTrue(db.in_transaction)
                    self.assertEqual(db.execute('SELECT x FROM fixture').fetchone()[0],'a;b')
                    raise RuntimeError('rollback')
            with store.read_connection() as db:self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='fixture'").fetchone())

if __name__=='__main__':unittest.main()
