"""Focused CORE retention regression runner; no network/provider endpoints.

Run with the existing venv and PYTHONPATH=$PWD. This is not a full-suite runner.
The three socket-dependent transport tests are deliberately not selected, not
marked expectedFailure and not counted as passes.
"""
import os
import unittest
from unittest.mock import patch

MODULES = (
    'tests.test_retention_backend_identity', 'tests.test_tracked_vector_destinations',
    'tests.test_retention_completion_fences',
    'tests.test_retention_receipts', 'tests.test_vector_invalidation',
    'tests.test_vector_store', 'tests.test_vector_provenance',
    'tests.test_schema_startup', 'tests.test_legacy_schema_preflight',
    'tests.test_cascade_forget', 'tests.test_vector_migration',
    'tests.test_recovery_migration_safety', 'tests.test_security',
)
SOCKET_TESTS = (
    'test_http_authenticated_preview_execute_receipt_and_replay',
    'test_http_public_chain_replay_conflict_and_scope_spoofing',
    'test_public_cli_lifecycle_with_authenticated_fake_loopback_endpoint',
)


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def main():
    os.environ['PALIMPSEST_EMBEDDING_ENABLED'] = '0'
    os.environ['PALIMPSEST_LANGFUSE_ENABLED'] = '0'
    suite = unittest.TestSuite(
        test for name in MODULES
        for test in flatten(unittest.defaultTestLoader.loadTestsFromName(name))
        if not test.id().endswith(SOCKET_TESTS))
    with patch('socket.socket.connect', side_effect=AssertionError('network forbidden')):
        result = unittest.TextTestRunner(verbosity=1).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
