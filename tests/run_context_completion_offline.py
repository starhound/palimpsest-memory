"""Cumulative context gate on merged master; synthetic DBs and loopback only.

This deliberately selects context, attribution, provider isolation and adjacent
retention/schema/metrics integration tests, not the complete repository suite.
No skips or expected-failure substitutions count as acceptance.
"""
import ipaddress
import json
import os
import socket
import unittest
from unittest.mock import patch

MODULES = (
    'tests.test_context_policy_final',
    'tests.test_context_security_review',
    'tests.test_hermes_context_completion',
    'tests.test_hermes_runtime_hooks',
    'tests.test_context_final_acceptance',
    'tests.test_context_full_loop',
    'tests.test_context_packet_budget',
    'tests.test_attribution_privacy.AttributionPrivacyTests',
    'tests.test_memory_improvements',
    'tests.test_context_hardening',
    'tests.test_context_packet_injection_gate',
    'tests.test_context_provider_framing',
    'tests.test_context_provider_integration',
    'tests.test_context_provider_contract',
    'tests.test_context_expansion_provider',
    'tests.test_hermes_provider_isolation',
    'tests.test_hermes_runtime_reliability',
    'tests.test_prefetch_citations',
    'tests.test_remote_context_http',
    'tests.test_stale_suppression_metrics',
    'tests.test_retention_completion_fences',
    'tests.test_schema_startup',
    'tests.test_legacy_schema_preflight',
)


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def main():
    os.environ.update({
        'PALIMPSEST_EMBEDDING_ENABLED': '0', 'REMOTE_GPU_EMBEDDING_URL': '',
        'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
        'PALIMPSEST_LANGFUSE_ENABLED': '0', 'LANGFUSE_ENABLED': '0',
        'OTEL_SDK_DISABLED': 'true',
    })
    connections = {'loopback': 0, 'blocked': 0}

    def guard(original):
        def connect(sock, address):
            host = address[0] if isinstance(address, tuple) and address else None
            try:
                loopback = host == 'localhost' or ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = False
            if not loopback:
                connections['blocked'] += 1
                raise AssertionError('non-loopback network forbidden in context gate')
            connections['loopback'] += 1
            return original(sock, address)
        return connect

    with patch.object(socket.socket, 'connect', guard(socket.socket.connect)), \
            patch.object(socket.socket, 'connect_ex', guard(socket.socket.connect_ex)):
        tests = [test for name in MODULES for test in flatten(
            unittest.defaultTestLoader.loadTestsFromName(name))]
        ids = [test.id() for test in tests]
        result = unittest.TextTestRunner(verbosity=1).run(unittest.TestSuite(tests))
    success = (result.wasSuccessful() and result.testsRun == len(ids)
               and not result.skipped and not result.expectedFailures
               and not connections['blocked'])
    print(json.dumps({
        'executions': result.testsRun, 'distinct_tests': len(set(ids)),
        'failures': len(result.failures), 'errors': len(result.errors),
        'skips': len(result.skipped), 'expected_failures': len(result.expectedFailures),
        'connections': connections, 'success': success,
    }, sort_keys=True), flush=True)
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(main())
