"""Actual generic Service/HTTP and CLI diagnostics; synthetic SQLite only."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts.operations import Argument, ContractError, REGISTRY, argument_schema
from palimpsest import filter_diagnostics as diagnostics
from palimpsest.security import Principal
from palimpsest.service import Service
from palimpsest.store import Store


class PublicQueryDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='public-diagnostics', workspace='w')
        self.admin = Principal('synthetic', 'owner', 'deploy', 'w', 'admin', 'credential')
        self.service = Service(self.store, require_principal=True)

    def fact(self, content='nebula MARKER_CONTENT', store=None, **kwargs):
        store = store or self.store
        kwargs.setdefault('owner_agent', 'owner')
        kwargs.setdefault('owner_deployment', 'deploy')
        row = store.remember(content, 'MARKER_SOURCE', **kwargs)
        store.provenance_repair(row['id'], user_confirmed=True)
        return row

    def assert_safe(self, payload, rows=()):
        text = json.dumps(payload)
        self.assertNotIn('MARKER', text)
        self.assertNotIn('nebula', text)
        for row in rows:
            self.assertNotIn(row['id'], text)

    def snapshot(self):
        with self.store._connection() as db:
            return '\n'.join(line for line in db.iterdump() if not any(
                name in line for name in ('audit_events', 'audit_chain', 'sqlite_sequence')))

    def test_metadata_is_optional_bounded_and_diagnostic_only(self):
        spec = REGISTRY['retrieval_diagnostics']
        self.assertEqual(spec.permission, 'diagnostic')
        self.assertFalse(spec.mutating)
        self.assertFalse(spec.required)
        self.assertEqual(argument_schema('retrieval_diagnostics', 'query'),
                         {'type': 'string', 'minLength': 1, 'maxLength': 8192})
        self.assertEqual(argument_schema('retrieval_diagnostics', 'limit')['maximum'], 1000)
        for key in ('minLength', 'maxLength'):
            for value in (True, -1, 1.5, '8192'):
                with self.assertRaises(TypeError):
                    Argument('string', ((key, value),))

    def test_service_real_query_counts_parity_audit_only_and_scope_first(self):
        rows = [self.fact(), self.fact(category='secret')]
        args = {'query': 'nebula', 'scan_limit': 2, 'limit': 1}
        before_search = self.service.dispatch('search', {'query': 'nebula'}, principal=self.admin)
        before = self.snapshot()
        result = self.service.dispatch('retrieval_diagnostics', args, principal=self.admin)
        self.assertEqual(result['version'], diagnostics.QUERY_VERSION)
        self.assertEqual(result['scoped_scanned'], 2)
        self.assertEqual(result['returned_count'], 1)
        self.assertEqual(result['stages']['category']['rejected'], 1)
        self.assertFalse(result['truncated'])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([e['outcome'] for e in self.store.audit_list(operation='retrieval_diagnostics')], ['ok'])
        self.fact(visibility='private', owner_agent='other')
        self.fact(visibility='private', owner_deployment='other')
        for namespace, workspace in (('other', 'w'), ('public-diagnostics', 'other')):
            other = Store(self.path, namespace=namespace, workspace=workspace, initialize=False)
            self.fact(store=other)
        self.assertEqual(self.service.dispatch('retrieval_diagnostics', args, principal=self.admin), result)
        self.assertEqual(self.service.dispatch('search', {'query': 'nebula'}, principal=self.admin), before_search)
        self.assert_safe(result, rows)
        self.assert_safe(self.store.audit_list(operation='retrieval_diagnostics'), rows)
        self.assertEqual(self.service.dispatch('retrieval_diagnostics', {}, principal=self.admin)['version'],
                         'filter-diagnostics-v1')

    def test_service_capability_refusal_hook_unavailable_and_audit_failure(self):
        self.fact()
        for principal in (None, Principal('p', 'owner', 'deploy', 'w', 'agent', 'c'),
                          Principal('p', 'owner', 'deploy', 'other', 'admin', 'c')):
            with patch.object(self.store, '_search_with_filter_diagnostics', side_effect=AssertionError('read before auth')):
                with self.assertRaises(PermissionError):
                    self.service.dispatch('retrieval_diagnostics', {'query': 'MARKER_QUERY', 'scan_limit': True}, principal=principal)
        self.assertEqual([e['outcome'] for e in self.store.audit_list(operation='retrieval_diagnostics')], ['denied'] * 3)
        with patch.object(Store, '_search_with_filter_diagnostics', None):
            with self.assertRaisesRegex(diagnostics.DiagnosticError, 'hook unavailable'):
                self.service.dispatch('retrieval_diagnostics', {'query': 'MARKER_QUERY'}, principal=self.admin)
        with patch.object(self.store, 'audit_event', side_effect=RuntimeError('audit unavailable')) as audit:
            with self.assertRaisesRegex(RuntimeError, 'audit unavailable'):
                self.service.dispatch('retrieval_diagnostics', {'query': 'nebula'}, principal=self.admin)
            self.assertEqual(audit.call_count, 1)
        self.assert_safe(self.store.audit_list(operation='retrieval_diagnostics'))

    def test_service_validation_refuses_without_payload_leakage(self):
        for args in ({'query': ''}, {'query': 'MARKER_QUERY', 'limit': True},
                     {'query': 'nebula', 'scan_limit': 1, 'limit': 2},
                     {'query': 'MARKER_QUERY', 'as_of': 'MARKER_TIME'}):
            with self.assertRaises(diagnostics.DiagnosticError) as caught:
                self.service.dispatch('retrieval_diagnostics', args, principal=self.admin)
            self.assert_safe(str(caught.exception))
        for key in ('principal', 'trusted_local', 'workspace', 'include_content', 'id'):
            with self.assertRaises(ContractError):
                self.service.dispatch('retrieval_diagnostics', {'query': 'MARKER_QUERY', key: 'MARKER_INPUT'}, principal=self.admin)
        self.assert_safe(self.store.audit_list(operation='retrieval_diagnostics'))

    def test_authenticated_http_actual_query_capability_scope_and_revocation(self):
        from tests.test_source_turn_transports import SourceTurnTransportTests
        harness = SourceTurnTransportTests('test_http_cross_principal_isolation_role_and_session')
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        call, service = harness.http_server()
        rows = [self.fact(store=service.store), self.fact(store=service.store, category='secret')]
        args = {'query': 'nebula', 'scan_limit': 2, 'limit': 1}
        status, payload = call('retrieval_diagnostics', args)
        self.assertEqual(status, 200, payload)
        result = payload['result']
        self.assertEqual(result['returned_count'], 1)
        self.assertEqual(result['stages']['category']['rejected'], 1)
        owner = service.security.authenticate('synthetic-owner-token')
        self.assertEqual(result, service.dispatch('retrieval_diagnostics', args, principal=owner))
        self.fact(store=service.store, visibility='private', owner_agent='other')
        self.assertEqual(call('retrieval_diagnostics', args), (200, payload))
        self.assertEqual(call('retrieval_diagnostics', {'query': 'quasar'})[1]['result']['scoped_scanned'], 0)
        for token in ('synthetic-other-token', 'synthetic-reader-token'):
            status, denied = call('retrieval_diagnostics', args, token=token)
            self.assertEqual(status, 403)
            self.assertNotIn('stages', json.dumps(denied))
            self.assert_safe(denied, rows)
        for key in ('principal', 'workspace', 'namespace', 'agent', 'deployment'):
            self.assertEqual(call('retrieval_diagnostics', dict(args, **{key: 'MARKER_INPUT'}))[0], 403)
        for extra in ({'trusted_local': True}, {'include_content': True}, {'limit': True}, {'query': ''}):
            status, error = call('retrieval_diagnostics', dict(args, **extra))
            self.assertEqual(status, 400)
            self.assert_safe(error, rows)
        self.assertEqual(call('retrieval_diagnostics', args, token='unknown')[0], 401)
        events = service.store.audit_list(operation='retrieval_diagnostics')
        self.assertIn('ok', [e['outcome'] for e in events])
        self.assertEqual(sum(e['outcome'] == 'denied' for e in events), 2)
        self.assert_safe(result, rows)
        self.assert_safe(events, rows)
        service.security.revoke(owner.credential_id, actor=owner)
        status, revoked = call('retrieval_diagnostics', args)
        self.assertEqual(status, 401)
        self.assertNotIn('stages', json.dumps(revoked))
        self.assert_safe(revoked, rows)
        self.assertEqual(service.store.audit_list(operation='retrieval_diagnostics'), events)

    def test_actual_cli_query_requires_local_capability_and_audits_no_memory_writes(self):
        rows = [self.fact(), self.fact(category='secret')]
        command = [sys.executable, '-m', 'palimpsest.cli', '--db', str(self.path),
                   '--namespace', 'public-diagnostics', '--workspace', 'w', 'retrieval-diagnostics',
                   '--query', 'nebula', '--limit', '1', '--scan-limit', '2']
        before = self.snapshot()
        denied = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(denied.returncode, 0)
        self.assert_safe(denied.stdout + denied.stderr, rows)
        run = subprocess.run(command + ['--trusted-local-diagnostics'], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertEqual(result['version'], diagnostics.QUERY_VERSION)
        self.assertEqual(result['returned_count'], 1)
        self.assertEqual(result['stages']['category']['rejected'], 1)
        self.assertEqual(self.snapshot(), before)
        self.assert_safe(result, rows)
        for flags in (['--limit', '3'], ['--query', ''], ['--as-of', 'MARKER_TIME']):
            run = subprocess.run(command + ['--trusted-local-diagnostics'] + flags, capture_output=True, text=True)
            self.assertNotEqual(run.returncode, 0)
            self.assert_safe(run.stdout + run.stderr, rows)
        events = self.store.audit_list(operation='retrieval_diagnostics')
        self.assertEqual([e['outcome'] for e in events].count('ok'), 1)
        self.assertEqual([e['outcome'] for e in events].count('denied'), 1)
        self.assertEqual([e['outcome'] for e in events].count('error'), 3)
        self.assert_safe(events, rows)


if __name__ == '__main__':
    unittest.main()
