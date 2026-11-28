"""Actual public-path fixtures must relinquish their plain SQLite handles."""

import io
import sqlite3
import unittest
from unittest.mock import patch


class SQLiteFixtureCustodyTests(unittest.TestCase):
    def test_public_security_fixtures_close_every_plain_sqlite_handle(self):
        names = (
            'tests.test_knowledge_public_api.KnowledgePublicAPITests.'
            'test_http_review_revision_acl_and_disconnect_workflow',
            'tests.test_knowledge_public_api.KnowledgePublicAPITests.'
            'test_first_feature_ddl_and_audit_failures_roll_back_schema_barrier',
            'tests.test_knowledge_public_api.KnowledgePublicAPITests.'
            'test_pre_feature_validator_refuses_the_four_checkpoint_feature_schema',
            'tests.test_bsc_projection_read_bounds.ProjectionReadBoundsTests.'
            'test_authenticated_http_oversized_cache_falls_back_without_read_writes',
            'tests.test_degraded_service_mode.DegradedServiceModeTests.'
            'test_degraded_startup_and_source_reads_are_schema_vault_and_scheduler_free',
            'tests.test_degraded_service_mode.DegradedServiceModeTests.'
            'test_degraded_http_and_mcp_entrypoints_skip_scheduler_and_preserve_drain_flags',
        )
        original = sqlite3.connect
        opened = []

        def connect(*args, **kwargs):
            db = original(*args, **kwargs)
            # Store supplies its own transactional factory and owns its handles;
            # these fixtures instead allocate ordinary sqlite3 connections.
            if type(db) is sqlite3.Connection:
                opened.append(db)
            return db

        output = io.StringIO()
        suite = unittest.defaultTestLoader.loadTestsFromNames(names)
        try:
            with patch('sqlite3.connect', side_effect=connect):
                result = unittest.TextTestRunner(stream=output, verbosity=2).run(suite)
            self.assertTrue(result.wasSuccessful(), output.getvalue())
            self.assertEqual(result.testsRun, len(names))
            self.assertFalse(result.skipped)
            self.assertEqual(len(opened), 7, 'all six allocation sites must be exercised')
            for index, db in enumerate(opened):
                with self.subTest(handle=index):
                    with self.assertRaises(sqlite3.ProgrammingError):
                        sqlite3.Connection.execute(db, 'SELECT 1')
        finally:
            # Deterministic cleanup even on RED; holding handles prevents GC
            # timing from hiding the baseline defect or emitting stray warnings.
            for db in opened:
                db.close()
