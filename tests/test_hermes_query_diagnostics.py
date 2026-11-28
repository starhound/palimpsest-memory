"""Issue 25: actual Hermes handler/_call -> authenticated fixture -> Service.

Only the RPC transport and Hermes base import are fixtures. Authentication,
revocation, Service, Store FTS/policy gates and audit writes execute for real in
synthetic SQLite. No MCP dependency, live endpoint, embeddings or model calls.
"""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from adapters import context_schema
from contracts.operations import ARGUMENT_METADATA, Argument, REGISTRY, argument_schema
from palimpsest.service import Service
from palimpsest.store import Store
from tests.test_hermes_provider_isolation import load_provider


class HermesQueryDiagnosticTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            'PALIMPSEST_EMBEDDING_ENABLED': '0', 'REMOTE_GPU_EMBEDDING_URL': '',
            'PALIMPSEST_MEMORY_BACKEND': 'deterministic', 'LANGFUSE_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='hermes-query-fixture', workspace='w')
        self.service = Service(self.store, require_principal=True)
        self.tokens = {
            'admin': 'SENSITIVE_ADMIN_TOKEN', 'regular': 'SENSITIVE_REGULAR_TOKEN',
            'private': 'SENSITIVE_PRIVATE_TOKEN', 'foreign': 'SENSITIVE_FOREIGN_TOKEN'}
        for name, role, workspace in (
                ('admin', 'admin', 'w'), ('regular', 'agent', 'w'),
                ('private', 'read-write', 'w'), ('foreign', 'admin', 'other')):
            self.service.security.provision(name, 'fixture', workspace, role,
                                            token=self.tokens[name])
        self.token = self.tokens['admin']
        # Restore the fixture's injected base modules after loading the actual
        # standalone provider, so this dedicated test does not pollute siblings.
        with patch.dict('sys.modules'):
            self.module = load_provider()
        self.provider = self.module.PalimpsestProvider()
        self.calls = []
        self.rows = []
        rpc = patch.object(self.provider, '_rpc', side_effect=self.rpc)
        rpc.start()
        self.addCleanup(rpc.stop)

    def rpc(self, method, params, **options):
        self.calls.append((method, copy.deepcopy(params), options))
        self.assertEqual(method, 'tools/call')
        self.assertEqual(params['name'], 'memory_retrieval_diagnostics')
        # Authenticate anew on every request: never cache a Principal across
        # revocation. Neither authority nor identity comes from tool arguments.
        principal = self.service.security.authenticate(self.token)
        result = self.service.dispatch('retrieval_diagnostics', params['arguments'],
                                       principal=principal)
        return {'content': [{'type': 'text', 'text': json.dumps(result)}]}

    def call(self, args):
        return json.loads(self.provider.handle_tool_call('memory_retrieval_diagnostics', args))

    def fact(self, store=None, **kwargs):
        store = store or self.store
        kwargs.setdefault('owner_agent', 'admin')
        kwargs.setdefault('owner_deployment', 'fixture')
        row = store.remember('nebula SENSITIVE_CONTENT', 'SENSITIVE_SOURCE', **kwargs)
        store.provenance_repair(row['id'], user_confirmed=True)
        self.rows.append(row)
        return row

    def assert_safe(self, payload):
        text = json.dumps(payload)
        for marker in ('SENSITIVE_', 'nebula', *(row['id'] for row in self.rows)):
            self.assertNotIn(marker, text)

    def events(self):
        return self.store.audit_list(operation='retrieval_diagnostics')

    def snapshot(self):
        with self.store._connection() as db:
            return '\n'.join(line for line in db.iterdump() if not any(
                table in line for table in ('audit_events', 'audit_chain', 'sqlite_sequence')))

    def test_generated_tool_artifact_and_canonical_bounds(self):
        tools = self.provider.get_tool_schemas()
        self.assertEqual(len(tools), 46)  # 45 prior tools + explicit correction batch
        self.assertEqual(len({tool['name'] for tool in tools}), 46)
        batch = next(tool for tool in tools if tool['name'] == 'memory_correction_batch')
        self.assertFalse(batch['annotations']['readOnlyHint'])
        self.assertEqual(batch['parameters']['properties']['items']['maxItems'], 20)
        self.assertEqual(tools, context_schema.generate_hermes_tools())
        self.assertEqual(context_schema.checked_in_source(), context_schema.generated_source())
        tool = next(tool for tool in tools if tool['name'] == 'memory_retrieval_diagnostics')
        parameters = tool['parameters']
        self.assertEqual(set(parameters['properties']), REGISTRY['retrieval_diagnostics'].args)
        self.assertNotIn('required', parameters)
        self.assertFalse(parameters['additionalProperties'])
        self.assertTrue(tool['annotations']['readOnlyHint'])
        self.assertEqual(REGISTRY['retrieval_diagnostics'].permission, 'diagnostic')
        self.assertNotIn(tool['name'], self.module._EVALUATION_READ_TOOLS)
        self.assertEqual(parameters['properties'], {
            'scan_limit': {'type': 'integer', 'minimum': 1, 'maximum': 1000, 'default': 200},
            'prefetch': {'type': 'boolean', 'default': False},
            'as_of': {'type': 'string'},
            'query': {'type': 'string', 'minLength': 1, 'maxLength': 8192},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 1000, 'default': 5}})
        for item in tools:
            operation = context_schema.canonical_operation(item['name'])
            for name, actual in item['parameters']['properties'].items():
                refused = name in context_schema.REFUSAL_FIELDS.get(item['name'], ())
                self.assertEqual(actual, argument_schema(operation, name, refused=refused))
        metadata = dict(ARGUMENT_METADATA)
        metadata['retrieval_diagnostics'] = dict(metadata['retrieval_diagnostics'])
        metadata['retrieval_diagnostics']['query'] = Argument(
            'string', (('minLength', 2), ('maxLength', 4096)))
        changed = next(t for t in context_schema.generate_hermes_tools(argument_metadata=metadata)
                       if t['name'] == tool['name'])
        self.assertEqual(changed['parameters']['properties']['query'],
                         {'type': 'string', 'minLength': 2, 'maxLength': 4096})

    def test_real_query_positive_scope_first_audit_only_and_legacy_inventory(self):
        self.fact()
        self.fact(category='secret')
        args = {'query': 'nebula', 'scan_limit': 2, 'limit': 1,
                'prefetch': False, 'as_of': '2099-01-01T00:00:00Z'}
        before = self.snapshot()
        result = self.call(args)
        self.assertEqual(result['version'], 'filter-diagnostics-query-v1')
        self.assertEqual(result['scoped_scanned'], 2)
        self.assertEqual(result['returned_count'], 1)
        self.assertEqual(result['stages']['category']['rejected'], 1)
        self.assertFalse(result['content_included'])
        self.assertFalse(result['truncated'])
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.calls[-1], ('tools/call', {
            'name': 'memory_retrieval_diagnostics', 'arguments': args}, {'retry': False}))
        self.fact(visibility='private', owner_agent='private')
        self.fact(visibility='private', owner_deployment='other')
        for namespace, workspace in (('other', 'w'), ('hermes-query-fixture', 'other')):
            other = Store(self.path, namespace=namespace, workspace=workspace, initialize=False)
            self.fact(store=other)
        self.assertEqual(self.call(args), result)
        principal = self.service.security.authenticate(self.token)
        direct = self.service.dispatch('retrieval_diagnostics', args, principal=principal)
        self.assertEqual(result, json.loads(self.module.frame_tool_result(direct)))
        self.assertEqual(self.call({'query': 'quasar', 'limit': 1})['scoped_scanned'], 0)
        self.assertEqual(self.call({})['version'], 'filter-diagnostics-v1')
        self.assertTrue(all(event['outcome'] == 'ok' for event in self.events()))
        self.assert_safe(result)
        self.assert_safe(self.events())

    def test_regular_private_owner_and_foreign_workspace_denied_before_scan(self):
        self.fact(visibility='private', owner_agent='private')
        for actor in ('regular', 'private', 'foreign'):
            self.token = self.tokens[actor]
            before = len(self.calls)
            with patch.object(self.store, '_search_with_filter_diagnostics',
                              side_effect=AssertionError('must not read before authorization')) as scan:
                result = self.call({'query': 'nebula', 'limit': 1})
            self.assertIn('error', result)
            self.assertNotIn('stages', result)
            self.assertNotIn('scoped_scanned', result)
            scan.assert_not_called()
            self.assertEqual(len(self.calls), before + 1)
            self.assertFalse(self.calls[-1][2]['retry'])
            self.assert_safe(result)
        self.assertEqual([event['outcome'] for event in self.events()], ['denied'] * 3)
        self.assert_safe(self.events())

    def test_revocation_and_unknown_credentials_fail_without_counts_or_new_audit(self):
        self.fact()
        args = {'query': 'nebula', 'limit': 1}
        self.assertEqual(self.call(args)['returned_count'], 1)
        principal = self.service.security.authenticate(self.token)
        self.service.security.revoke(principal.credential_id, actor=principal)
        events = self.events()
        for token in (self.token, 'SENSITIVE_UNKNOWN_TOKEN', ''):
            self.token = token
            before = len(self.calls)
            with patch.object(self.service, 'dispatch', side_effect=AssertionError('auth first')) as dispatch:
                result = self.call(args)
            dispatch.assert_not_called()
            self.assertIn('error', result)
            self.assertNotIn('stages', result)
            self.assertEqual(len(self.calls), before + 1)
            self.assertEqual(self.events(), events)
            self.assert_safe(result)
        self.assert_safe(events)

    def test_scope_capability_injection_and_evaluation_gate_never_dispatch(self):
        for key in ('workspace', 'principal', 'agent', 'deployment', 'namespace',
                    'trusted_local', 'include_content', 'id', 'category', 'limit_override'):
            before = len(self.calls)
            result = self.call({'query': 'nebula', key: 'SENSITIVE_INPUT'})
            self.assertIn('error', result)
            self.assertEqual(len(self.calls), before)
            self.assert_safe(result)
        result = self.call({'query': 'nebula', 'limit': {'principal': 'SENSITIVE_INPUT'}})
        self.assertIn('error', result)
        self.assertEqual(self.calls, [])
        self.provider.read_only = True
        for args in ({}, {'query': 'nebula', 'limit': 1}):
            self.assertEqual(self.call(args)['error'], 'evaluation provider is read-only')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.events(), [])

    def test_invalid_bounds_safe_errors_and_no_retry(self):
        for extra in ({'query': ''}, {'query': 'x' * 8193}, {'limit': True},
                      {'limit': 0}, {'limit': 1001}, {'scan_limit': True},
                      {'scan_limit': 0}, {'scan_limit': 1001},
                      {'limit': 2, 'scan_limit': 1}, {'prefetch': 'SENSITIVE_INPUT'},
                      {'as_of': 'SENSITIVE_TIME'}):
            before = len(self.calls)
            result = self.call({'query': 'nebula', 'limit': 1, **extra})
            self.assertIn('error', result)
            self.assertNotIn('stages', result)
            self.assertEqual(len(self.calls), before + 1)
            self.assertFalse(self.calls[-1][2]['retry'])
            self.assert_safe(result)
        self.assertTrue(all(event['outcome'] == 'error' for event in self.events()))
        self.assert_safe(self.events())

    def test_bounded_sample_truncation_and_audit_failure_no_partial_result(self):
        for _ in range(3):
            self.fact()
        result = self.call({'query': 'nebula', 'scan_limit': 1, 'limit': 1})
        self.assertEqual(result['scoped_scanned'], 1)
        self.assertEqual(result['returned_count'], 1)
        self.assertTrue(result['truncated'])
        self.assertIn('scan_limit', result['truncation_reasons'])
        self.assert_safe(result)
        before = len(self.calls)
        events = self.events()
        with patch.object(self.store, 'audit_event', side_effect=RuntimeError('SENSITIVE_AUDIT')) as audit:
            failed = self.call({'query': 'nebula', 'limit': 1})
        self.assertEqual(audit.call_count, 1)
        self.assertEqual(len(self.calls), before + 1)
        self.assertEqual(self.events(), events)
        self.assertIn('error', failed)
        self.assertNotIn('stages', failed)
        self.assert_safe(failed)
        self.assert_safe(events)


if __name__ == '__main__':
    unittest.main()
