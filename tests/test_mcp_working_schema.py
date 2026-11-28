"""Original issue 36 working-memory discovery/admission regression, offline."""
import asyncio
import copy
import unittest
from unittest.mock import Mock, patch

try:
    from adapters import palimpsest_mcp as adapter
except ModuleNotFoundError as exc:
    if exc.name != 'mcp':
        raise
    adapter = None

from adapters.contract_parity import (
    check_mcp_annotation_parity, check_mcp_schema_parity, check_mcp_type_parity,
)
from contracts.operations import ARGUMENT_METADATA, REGISTRY
from evaluation.offline import fixture_service, isolated_environment
from palimpsest.store import Store


@unittest.skipIf(adapter is None, 'MCP extra not installed')
class WorkingMemoryMcpSchemaTests(unittest.TestCase):
    def setUp(self):
        environment = isolated_environment()
        environment.__enter__()
        self.addCleanup(environment.__exit__, None, None, None)

    def tools(self):
        return {t.name: t for t in asyncio.run(adapter.mcp.list_tools())}

    def test_actual_discovery_matches_all_three_canonical_operations(self):
        live = self.tools()
        for suffix in ('add', 'get', 'clear'):
            operation = 'working_memory_' + suffix
            tool = live['memory_working_' + suffix]
            schema = tool.inputSchema
            with self.subTest(operation=operation):
                self.assertEqual(set(ARGUMENT_METADATA[operation]), REGISTRY[operation].args)
                self.assertEqual(set(schema['properties']), REGISTRY[operation].args)
                self.assertEqual(set(schema['required']), REGISTRY[operation].required)
                self.assertFalse(schema['additionalProperties'])
                for field, node in ARGUMENT_METADATA[operation].items():
                    actual = {k: v for k, v in schema['properties'][field].items() if k != 'title'}
                    self.assertEqual(actual, node.to_schema())
                self.assertTrue(check_mcp_schema_parity([tool], REGISTRY).ok)
                self.assertTrue(check_mcp_type_parity([tool], REGISTRY).ok)
                self.assertTrue(check_mcp_annotation_parity([tool], REGISTRY).ok)

    def test_invalid_bounds_rejected_by_actual_mcp_and_real_store_before_dispatch(self):
        for suffix in ('add', 'get'):
            arguments = {'session_id': 'synthetic-session'}
            if suffix == 'add':
                arguments['content'] = 'synthetic working memory'
            for limit in (0, 1001):
                with self.subTest(operation=suffix, limit=limit):
                    receiver = Mock()
                    with self.assertRaisesRegex(ValueError, 'limit must be between 1 and 1000'):
                        getattr(Store, 'working_memory_' + suffix)(receiver, **arguments, limit=limit)
                    receiver._connection.assert_not_called()
                    with patch.object(adapter, 'get_service') as service:
                        with self.assertRaises(adapter.ToolError):
                            asyncio.run(adapter.mcp.call_tool('memory_working_' + suffix, dict(arguments, limit=limit)))
                        service.assert_not_called()

    def test_negative_bound_optional_field_and_default_drift_sentinels(self):
        live = self.tools()
        mutations = (
            ('add', 'limit', 'minimum', None),
            ('add', 'limit', 'maximum', None),
            ('add', 'limit', 'default', 21),
            ('add', 'source', None, None),
            ('add', 'limit', None, None),
            ('get', 'limit', 'maximum', None),
            ('get', 'limit', None, None),
            ('clear', 'session_id', 'type', 'integer'),
        )
        for suffix, field, key, value in mutations:
            with self.subTest(operation=suffix, field=field, key=key):
                name = 'memory_working_' + suffix
                schema = copy.deepcopy(live[name].inputSchema)
                if key is None:
                    del schema['properties'][field]
                elif value is None:
                    schema['properties'][field].pop(key, None)
                else:
                    schema['properties'][field][key] = value
                report = check_mcp_type_parity([{'name': name, 'parameters': schema}], REGISTRY)
                self.assertFalse(report.ok, report)
                self.assertIn(field, report.undocumented_gaps[name])

    def test_real_store_accepts_both_boundaries_and_keeps_private_working_semantics(self):
        with fixture_service() as service:
            for limit in (1, 1000):
                with self.subTest(limit=limit):
                    row = service.store.working_memory_add('synthetic-session', 'synthetic memory', limit=limit)
                    self.assertEqual(row['visibility'], 'private')
                    self.assertEqual(row['memory_type'], 'working')
                    self.assertEqual(row['source'], 'session')
                    rows = service.store.working_memory_get('synthetic-session', limit=limit)
                    self.assertEqual([item['id'] for item in rows], [row['id']])
                    self.assertEqual(service.store.working_memory_clear('synthetic-session'),
                                     {'session_id': 'synthetic-session', 'cleared': 1})
                    self.assertEqual(service.store.working_memory_get('synthetic-session'), [])

    def test_valid_boundaries_defaults_clear_and_server_scope_unchanged(self):
        service = Mock()
        service.dispatch.return_value = {'ok': True}
        with patch.object(adapter, 'get_service', return_value=service):
            for suffix in ('add', 'get', 'clear'):
                base = {'session_id': 'synthetic-session'}
                if suffix == 'add':
                    base['content'] = 'synthetic working memory'
                calls = [base] if suffix == 'clear' else [base, dict(base, limit=1), dict(base, limit=1000)]
                for arguments in calls:
                    with self.subTest(operation=suffix, arguments=arguments):
                        asyncio.run(adapter.mcp.call_tool('memory_working_' + suffix, arguments))
                        expected = dict(arguments)
                        if suffix != 'clear':
                            expected.setdefault('limit', 20)
                        if suffix == 'add':
                            expected['source'] = 'session'
                        self.assertEqual(service.dispatch.call_args.args,
                                         ('working_memory_' + suffix, expected))
                if suffix == 'add':
                    asyncio.run(adapter.mcp.call_tool('memory_working_add', dict(base, source='synthetic-source')))
                    self.assertEqual(service.dispatch.call_args.args[1]['source'], 'synthetic-source')
                for field in ('workspace', 'principal', 'agent'):
                    service.reset_mock()
                    with self.assertRaises(adapter.ToolError):
                        asyncio.run(adapter.mcp.call_tool('memory_working_' + suffix, dict(base, **{field: 'caller-owned'})))
                    service.dispatch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
