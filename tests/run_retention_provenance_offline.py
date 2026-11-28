"""Combined PR #124 retained 199-test gate and complete PR #139 122-execution gate.

Existing venv, PYTHONPATH=$PWD, synthetic databases/providers only. No full suite.
Only the three exclusions in run_retention_binding_offline are permitted.
Actual sockets are limited to four explicitly named loopback diagnostic tests;
MCP transports run in-process. PR #139 repeats 14 producer tests intentionally.
"""
import ipaddress
import json
import os
import socket
import unittest
from unittest.mock import patch

from tests.run_retention_binding_offline import MODULES, SOCKET_TESTS, flatten

TEMPORAL = (
    'test_validity_and_retention_boundaries_match_store_service_and_search_rerankers',
    'test_as_of_never_revives_deleted_or_permanently_ineligible_facts',
    'test_entity_neighbor_obeys_current_validity_and_retention',
    'test_compact_stored_offsets_and_malformed_retention_fail_closed',
)
PROVENANCE_GROUPS = (
    ('compatibility', 39, (
        'tests.test_retrieval_hardening', 'tests.test_relationship_retrieval',
        'tests.test_store_query_diagnostics_core',
        *('tests.test_temporal_expiry_parity.TemporalExpiryParityTests.' + name for name in TEMPORAL),
    )),
    ('targeted', 24, ('tests.test_unverifiable_retrieval', 'tests.test_store_query_diagnostics_core')),
    ('public-diagnostics', 55, (
        'tests.test_filter_diagnostics', 'tests.test_query_filter_diagnostics',
        'tests.test_query_diagnostic_public', 'tests.test_filter_diagnostic_transports',
        'tests.test_diagnostic_error_boundaries', 'tests.test_mcp_query_diagnostics',
        'tests.test_hermes_query_diagnostics',
    )),
    ('provenance-diagnostics', 4, ('tests.test_provenance_filter_diagnostics',)),
)
LOOPBACK_TESTS = frozenset((
    'tests.test_query_diagnostic_public.PublicQueryDiagnosticTests.test_authenticated_http_actual_query_capability_scope_and_revocation',
    'tests.test_filter_diagnostic_transports.FilterDiagnosticTransportTests.test_authenticated_http_roles_scope_counts_secrets_and_revocation',
    'tests.test_diagnostic_error_boundaries.DiagnosticErrorBoundaryTests.test_http_audit_exceptions_are_fixed_status_preserving_and_rollback',
    'tests.test_diagnostic_error_boundaries.DiagnosticErrorBoundaryTests.test_http_auth_scope_and_non_diagnostic_errors_are_unchanged',
))


def load(names):
    return [test for name in names for test in flatten(unittest.defaultTestLoader.loadTestsFromName(name))]


class NetworkGuard:
    def __init__(self):
        self.active = None
        self.allowed = 0
        self.blocked = 0
        self.connect = socket.socket.connect
        self.connect_ex = socket.socket.connect_ex

    def check(self, address):
        try:
            loopback = isinstance(address, tuple) and ipaddress.ip_address(address[0]).is_loopback
        except ValueError:
            loopback = False
        if self.active not in LOOPBACK_TESTS or not loopback:
            self.blocked += 1
            raise AssertionError('network forbidden outside named loopback diagnostic fixtures')
        self.allowed += 1


class GuardedResult(unittest.TextTestResult):
    def startTest(self, test):
        self.guard.active = test.id()
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        self.guard.active = None


def main():
    os.environ.update({
        'PALIMPSEST_EMBEDDING_ENABLED': '0', 'REMOTE_GPU_EMBEDDING_URL': '',
        'PALIMPSEST_LANGFUSE_ENABLED': '0', 'LANGFUSE_ENABLED': '0',
        'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
    })
    retained = [test for test in load(MODULES) if not test.id().endswith(SOCKET_TESTS)]
    assert len(retained) == 199, 'retained test inventory changed'
    groups = [('retention', retained)]
    for label, expected, names in PROVENANCE_GROUPS:
        tests = load(names)
        assert len(tests) == expected, (label, len(tests), expected)
        groups.append((label, tests))
    guard = NetworkGuard()
    GuardedResult.guard = guard

    def connect(sock, address):
        guard.check(address)
        return guard.connect(sock, address)

    def connect_ex(sock, address):
        guard.check(address)
        return guard.connect_ex(sock, address)

    success = True
    reports = []
    with patch.object(socket.socket, 'connect', connect), patch.object(socket.socket, 'connect_ex', connect_ex):
        for label, tests in groups:
            ids = [test.id() for test in tests]
            print('GATE ' + label, flush=True)
            result = unittest.TextTestRunner(verbosity=2, resultclass=GuardedResult).run(unittest.TestSuite(tests))
            reports.append(dict(group=label, executions=result.testsRun, distinct=len(set(ids)),
                                failures=len(result.failures), errors=len(result.errors),
                                skips=len(result.skipped), test_ids=ids))
            success &= result.wasSuccessful() and not result.skipped
    ids = [ident for report in reports for ident in report['test_ids']]
    print(json.dumps(dict(groups=reports, total_executions=len(ids), distinct_tests=len(set(ids)),
                          loopback_connects=guard.allowed,
                          blocked_connects=guard.blocked, success=bool(success and not guard.blocked)), indent=2))
    return 0 if success and not guard.blocked else 1


if __name__ == '__main__':
    raise SystemExit(main())
