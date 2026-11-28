"""Execute account fixtures and prove explicit SQLite connection custody."""
import io
import sqlite3
import unittest
from unittest.mock import patch

from tests import test_knowledge_accounts as fixtures


class AccountFixtureCustodyTests(unittest.TestCase):
    def test_existing_account_fixtures_close_every_memory_store(self):
        original = fixtures.MemoryStore
        connections = []

        def tracked(*args, **kwargs):
            store = original(*args, **kwargs)
            connections.append(store.db)
            return store

        suite = unittest.TestSuite(
            unittest.defaultTestLoader.loadTestsFromTestCase(case)
            for case in (fixtures.SourceAccountsTests, fixtures.CredentialVaultTests)
        )
        output = io.StringIO()
        try:
            with patch.object(fixtures, "MemoryStore", side_effect=tracked):
                result = unittest.TextTestRunner(stream=output).run(suite)
            self.assertTrue(result.wasSuccessful(), output.getvalue())
            # New account scenarios may allocate more stores. Keep the original
            # coverage floor while checking custody for every captured handle.
            self.assertGreaterEqual(len(connections), 10)
            for index, db in enumerate(connections):
                with self.subTest(allocation=index):
                    with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed database"):
                        db.execute("SELECT 1")
        finally:
            # Contain RED too: retained handles must not leak from the regression.
            for db in connections:
                db.close()
