"""Owned SQLite handles must close on fixture success and refusal paths.

Inspect handles directly so this guard also works before Python 3.13 introduced
sqlite destructor ResourceWarning. Retaining handles here is diagnostic only;
all are closed in finally even on RED, without weakening tested assertions.
"""
import sqlite3
import unittest
from unittest.mock import patch

MODULES = ('tests.test_store', 'tests.test_store_v2', 'tests.test_store_extended',
           'tests.test_tracked_vector_destinations', 'tests.test_typed_abstention',
           'tests.test_hms_vector_fusion',
           'tests.test_hybrid_memory', 'tests.test_prefetch_citations',
           'tests.test_subscription_study', 'tests.test_managed_subscription')


def leaves(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from leaves(item)
        else:
            yield item


class SQLiteCustodyTests(unittest.TestCase):
    def test_fixture_and_receipt_connections_are_explicitly_closed(self):
        original = sqlite3.connect
        for module in MODULES:
            for case in leaves(unittest.defaultTestLoader.loadTestsFromName(module)):
                with self.subTest(case=case.id()):
                    handles = []
                    closed = set()
                    factories = {}
                    def opened(*args, **kwargs):
                        self.assertLessEqual(len(args), 5, 'positional factory requires explicit handling')
                        base = kwargs.get('factory', sqlite3.Connection)
                        if base not in factories:
                            class Tracked(base):
                                def close(connection):
                                    super().close()
                                    closed.add(id(connection))
                            factories[base] = Tracked
                        kwargs['factory'] = factories[base]
                        db = original(*args, **kwargs)
                        handles.append(db)
                        return db
                    try:
                        with patch('sqlite3.connect', side_effect=opened):
                            result = unittest.TestResult()
                            case.run(result)
                        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
                        leaked = sum(id(db) not in closed for db in handles)
                        self.assertEqual(leaked, 0, 'owner returned without closing SQLite handles')
                    finally:
                        for db in handles:
                            if id(db) not in closed:
                                db.close()
