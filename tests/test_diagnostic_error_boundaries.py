"""Synthetic audit failures at real HTTP/CLI diagnostic outward boundaries."""
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from palimpsest import cli
from palimpsest.filter_diagnostics import DiagnosticError
from palimpsest.store import Store


CANARY = 'SYNTHETIC_AUDIT_EXCEPTION_CANARY'
MESSAGE = 'retrieval diagnostics failed; no counts available'
ERRORS = (ValueError, PermissionError, DiagnosticError, RuntimeError)


class DiagnosticErrorBoundaryTests(unittest.TestCase):
    def setUp(self):
        from tests.test_source_turn_transports import SourceTurnTransportTests
        environment = patch.dict(os.environ, {
            'PALIMPSEST_EMBEDDING_ENABLED': '0', 'REMOTE_GPU_EMBEDDING_URL': '',
            'PALIMPSEST_MEMORY_BACKEND': 'deterministic', 'LANGFUSE_ENABLED': '0',
            'PALIMPSEST_LANGFUSE_ENABLED': '0'})
        environment.start()
        self.addCleanup(environment.stop)
        harness = SourceTurnTransportTests('test_http_cross_principal_isolation_role_and_session')
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        self.call, self.service = harness.http_server()
        self.store = self.service.store
        self.path = harness.path
        self.store.remember('nebula synthetic secret', 'synthetic-source', category='secret')

    def snapshot(self):
        with self.store._connection() as db:
            return '\n'.join(db.iterdump())

    def assert_safe(self, text):
        self.assertNotIn(CANARY, text)
        for field in ('stages', 'scoped_scanned', 'returned_count', 'policy_eligible'):
            self.assertNotIn(field, text)

    def test_http_audit_exceptions_are_fixed_status_preserving_and_rollback(self):
        for query in (None, 'nebula'):
            args = {} if query is None else {'query': query}
            # Exercise successful producer, Store denial, Store validation and
            # Service contract rejection; every route must attempt audit once.
            for phase in ('ok', 'denied', 'invalid', 'contract'):
                payload = dict(args)
                if phase == 'invalid':
                    payload['scan_limit'] = 0
                if phase == 'contract':
                    payload['include_content'] = True
                token = 'synthetic-reader-token' if phase == 'denied' else 'synthetic-owner-token'
                for error_type in ERRORS:
                    with self.subTest(query=query, phase=phase, error=error_type.__name__):
                        before = self.snapshot()
                        original = self.store.audit_event
                        exc = error_type(CANARY)
                        exc.code = CANARY  # Arbitrary provider codes are not safe either.

                        def fail(*args, **kwargs):
                            if phase == 'ok':
                                original(*args, **kwargs)
                            raise exc

                        with patch.object(self.store, 'audit_event', side_effect=fail) as audit:
                            status, result = self.call('retrieval_diagnostics', payload, token=token)
                        expected = 403 if error_type is PermissionError else 500 if error_type is RuntimeError else 400
                        self.assertEqual(status, expected)
                        self.assertEqual(result, {'error': {'code': 'diagnostic_failed', 'message': MESSAGE}})
                        self.assert_safe(json.dumps(result))
                        self.assertEqual(audit.call_count, 1)
                        self.assertEqual(self.snapshot(), before)

    def test_http_auth_scope_and_non_diagnostic_errors_are_unchanged(self):
        with patch.object(self.store, 'audit_event', side_effect=AssertionError('unexpected audit')) as audit:
            self.assertEqual(self.call('retrieval_diagnostics', {}, token='unknown')[0], 401)
            self.assertEqual(self.call('retrieval_diagnostics', {}, headers={'X-Palimpsest-Agent': 'other'})[0], 403)
            self.assertEqual(audit.call_count, 0)
        self.assertEqual(self.call('retrieval_diagnostics', {'workspace': CANARY})[0], 403)
        for error_type, status, code in ((PermissionError, 403, 'forbidden'),
                                         (ValueError, 400, 'invalid_request'),
                                         (RuntimeError, 500, 'internal_error')):
            with patch.object(self.service, 'dispatch', side_effect=error_type(CANARY)):
                actual, result = self.call('health', {})
            self.assertEqual((actual, result['error']['code']), (status, code))
            self.assertEqual(result['error']['message'], 'internal server error' if status == 500 else CANARY)
        principal = self.service.security.authenticate('synthetic-owner-token')
        self.service.security.revoke(principal.credential_id, actor=principal)
        with patch.object(self.store, 'audit_event') as audit:
            self.assertEqual(self.call('retrieval_diagnostics', {})[0], 401)
            audit.assert_not_called()

    def command(self, *flags):
        return ['palimpsest', '--db', str(self.path), '--namespace', 'source-http',
                '--workspace', 'w', 'retrieval-diagnostics', *flags]

    def test_cli_audit_exceptions_are_fixed_no_traceback_and_rollback(self):
        for query in ((), ('--query', 'nebula')):
            for phase in ('ok', 'denied', 'invalid'):
                flags = list(query)
                if phase != 'denied':
                    flags.append('--trusted-local-diagnostics')
                if phase == 'invalid':
                    flags += ['--scan-limit', '0']
                for error_type in ERRORS:
                    with self.subTest(query=query, phase=phase, error=error_type.__name__):
                        before = self.snapshot()
                        original = Store.audit_event
                        exc = error_type(CANARY)

                        def fail(store, *args, **kwargs):
                            if phase == 'ok':
                                original(store, *args, **kwargs)
                            raise exc

                        stdout, stderr = io.StringIO(), io.StringIO()
                        with patch.object(sys, 'argv', self.command(*flags)), \
                                patch.object(Store, 'audit_event', autospec=True, side_effect=fail) as audit, \
                                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                            with self.assertRaises(SystemExit) as caught:
                                cli.main()
                        self.assertEqual(caught.exception.code, 'error: diagnostic_failed: ' + MESSAGE)
                        self.assertIs(caught.exception.__context__, exc)
                        self.assertEqual(stdout.getvalue() + stderr.getvalue(), '')
                        self.assert_safe(str(caught.exception))
                        self.assertEqual(audit.call_count, 1)
                        self.assertEqual(self.snapshot(), before)

    def test_cli_subprocess_audit_failures_have_no_exception_chain(self):
        # Exercise the interpreter's actual SystemExit rendering, not just main().
        for error_type in ERRORS:
            for query in ((), ('--query', 'nebula')):
                with self.subTest(error=error_type.__name__, query=query):
                    program = ('from unittest.mock import patch; from palimpsest.store import Store; '
                               'from palimpsest.filter_diagnostics import DiagnosticError; '
                               'from palimpsest.cli import main; '
                               'p=patch.object(Store,"audit_event",side_effect=' + error_type.__name__ +
                               '("' + CANARY + '")); p.start(); main()')
                    run = subprocess.run([sys.executable, '-c', program,
                                          *self.command('--trusted-local-diagnostics', *query)[1:]],
                                         capture_output=True, text=True, timeout=15)
                    self.assertEqual(run.returncode, 1)
                    self.assertEqual(run.stdout, '')
                    self.assertEqual(run.stderr, 'error: diagnostic_failed: ' + MESSAGE + '\n')
                    self.assert_safe(run.stderr)

    def test_cli_setup_failure_is_sanitized_and_other_errors_are_unchanged(self):
        with patch.object(sys, 'argv', self.command('--trusted-local-diagnostics')), \
                patch.object(cli.Service, 'open_database', side_effect=PermissionError(CANARY)):
            with self.assertRaises(SystemExit) as caught:
                cli.main()
        self.assertEqual(caught.exception.code, 'error: diagnostic_failed: ' + MESSAGE)
        with patch.object(sys, 'argv', ['palimpsest', 'temporal-normalize', 'synthetic']), \
                patch('palimpsest.temporal.normalize', side_effect=ValueError(CANARY)):
            with self.assertRaises(SystemExit) as caught:
                cli.main()
        self.assertEqual(caught.exception.code, 'error: ' + CANARY)


if __name__ == '__main__':
    unittest.main()
