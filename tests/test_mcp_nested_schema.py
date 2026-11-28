"""Issue 36 nested MCP acceptance, actual discovery/calls; no live services."""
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
from adapters.contract_parity import check_mcp_type_parity
from contracts.operations import ARGUMENT_METADATA, REFUSAL_ARGUMENT_METADATA, REGISTRY


ACCEPTED = {
    'memory_search': ('relationship_policy', 'typo_policy', 'expansion_policy',
                      'diversity_policy', 'normalization_policy'),
    'memory_search_hybrid': ('relationship_policy', 'typo_policy', 'expansion_policy',
                             'diversity_policy', 'normalization_policy'),
    'memory_retrieval_attribution': ('expansion_policy',),
    'memory_context_packet': ('expansion_policy',),
}
BASES = {
    'relationship_policy': {},
    'typo_policy': {'terms': ['postgres']},
    'expansion_policy': {'version': 'query-expansion-v1', 'aliases': ['postgres-engine']},
    'diversity_policy': {'version': 'result-diversity-v2'},
    'normalization_policy': {'language': 'fr', 'terms': ['cafe']},
}


def tools():
    return {t.name: t for t in asyncio.run(adapter.mcp.list_tools())}


def value_branch(schema):
    branches = [s for s in schema.get('anyOf', [schema]) if s.get('type') != 'null']
    assert len(branches) == 1, schema
    return branches[0]


@unittest.skipIf(adapter is None, 'MCP extra not installed')
class NestedMcpSchemaTests(unittest.TestCase):
    def test_actual_list_tools_nested_schemas_match_canonical(self):
        live = tools()
        for name, fields in ACCEPTED.items():
            for field in fields:
                with self.subTest(tool=name, field=field):
                    prop = live[name].inputSchema['properties'][field]
                    self.assertEqual(value_branch(prop), ARGUMENT_METADATA[name.removeprefix('memory_')][field].to_schema())
                    self.assertIn({'type': 'null'}, prop['anyOf'])
                    self.assertIsNone(prop['default'])
                    self.assertNotIn(field, live[name].inputSchema.get('required', []))
        for operation, fields in REFUSAL_ARGUMENT_METADATA.items():
            for field, node in fields.items():
                if field.endswith('_policy'):
                    self.assertEqual(value_branch(live['memory_' + operation].inputSchema['properties'][field]), node.to_schema())

    def test_malformed_nested_values_refused_before_dispatch(self):
        invalid = {
            'relationship_policy': [{'max_hops': 4}, {'max_work': 0}, {'max_hops': True}, {'max_hops': 1.0}, {'max_hops': '1'}, {'unknown': 1}],
            'typo_policy': [{}, {'terms': []}, {'terms': ['postgres', 'postgre']}, {'terms': ['UPPER']}, {'terms': [7]}, {'terms': ['postgres'], 'candidate_limit': 65}],
            'expansion_policy': [{}, {'version': 'query-expansion-v1'}, {'version': 'wrong', 'aliases': ['postgres-engine']}, {'version': 'query-expansion-v1', 'aliases': ['unreviewed']}],
            'diversity_policy': [{'version': 'result-diversity-future'}, {'version': 'result-diversity-v3', 'candidate_limit': 0}, {'version': 'result-diversity-v3', 'candidate_limit': 257}, {'version': 'result-diversity-v3', 'unknown_key': True}],
            'normalization_policy': [{'language': 'fr'}, {'terms': ['cafe']}, {'language': 'fr', 'terms': []}, {'language': 'fr', 'terms': ['a', 'b', 'c', 'd']}, {'language': 'fr', 'terms': ['cafe'], 'unknown': True}],
        }
        with patch.object(adapter, 'get_service') as service:
            for name, fields in ACCEPTED.items():
                for field in fields:
                    for value in invalid[field]:
                        with self.subTest(tool=name, field=field, value=value):
                            with self.assertRaises(adapter.ToolError):
                                asyncio.run(adapter.mcp.call_tool(name, {'query': 'postgres database', field: value}))
            service.assert_not_called()

    def test_valid_policy_null_and_omission_forward_unchanged(self):
        service = Mock()
        service.dispatch.return_value = {'ok': True}
        with patch.object(adapter, 'get_service', return_value=service):
            for name, fields in ACCEPTED.items():
                for field in fields:
                    for value in (None, BASES[field]):
                        arguments = {'query': 'postgres database', field: copy.deepcopy(value)}
                        asyncio.run(adapter.mcp.call_tool(name, arguments))
                        forwarded = service.dispatch.call_args.args[1]
                        if value is None:
                            self.assertNotIn(field, forwarded)
                        else:
                            self.assertEqual(forwarded[field], value)
                            self.assertEqual(arguments[field], value)
                    asyncio.run(adapter.mcp.call_tool(name, {'query': 'postgres database'}))
                    self.assertNotIn(field, service.dispatch.call_args.args[1])

    def test_recursive_negative_drift_sentinels(self):
        original = tools()['memory_search_hybrid'].inputSchema
        mutations = (
            ('relationship_policy', ('properties', 'max_hops', 'maximum'), 999),
            ('relationship_policy', ('properties', 'max_hops', 'minimum'), None),
            ('relationship_policy', ('properties', 'max_hops', 'default'), 999),
            ('relationship_policy', ('properties', 'max_hops'), None),
            ('relationship_policy', ('additionalProperties',), True),
            ('typo_policy', ('required',), []),
            ('typo_policy', ('properties', 'terms', 'items', 'pattern'), None),
            ('typo_policy', ('properties', 'terms', 'items', 'type'), 'integer'),
            ('typo_policy', ('properties', 'terms', 'minItems'), None),
            ('typo_policy', ('properties', 'terms', 'maxItems'), 2),
            ('expansion_policy', ('required',), ['version']),
            ('expansion_policy', ('properties', 'aliases', 'items', 'enum'), ['other']),
        )
        for field, path, value in mutations:
            with self.subTest(field=field, path=path):
                changed = copy.deepcopy(original)
                node = value_branch(changed['properties'][field])
                for part in path[:-1]:
                    node = node[part]
                if value is None:
                    del node[path[-1]]
                else:
                    node[path[-1]] = value
                report = check_mcp_type_parity([{'name': 'memory_search_hybrid', 'parameters': changed}], REGISTRY)
                self.assertFalse(report.ok, report)
                self.assertTrue(report.undocumented_gaps['memory_search_hybrid'][field])

    def test_optional_field_omission_and_explicit_default_drift_detected(self):
        for name, field, remove in (('memory_search_hybrid', 'limit', True), ('memory_context_packet', 'budget', False)):
            schema = copy.deepcopy(tools()[name].inputSchema)
            if remove:
                del schema['properties'][field]
            else:
                schema['properties'][field]['default'] = 999
            self.assertFalse(check_mcp_type_parity([{'name': name, 'parameters': schema}], REGISTRY).ok)

    def test_nullable_normalization_retains_outer_defaults_and_rejects_other_unions(self):
        schema = copy.deepcopy(tools()['memory_search_hybrid'].inputSchema)
        field = schema['properties']['relationship_policy']
        field['anyOf'].reverse()
        self.assertTrue(check_mcp_type_parity([{'name': 'memory_search_hybrid', 'parameters': schema}], REGISTRY).ok)
        field['anyOf'].append({'type': 'string'})
        self.assertFalse(check_mcp_type_parity([{'name': 'memory_search_hybrid', 'parameters': schema}], REGISTRY).ok)

    def test_refusal_fields_keep_wrapper_refusal_even_for_malformed_policies(self):
        from contracts.operations import UnsupportedArgument
        with patch.object(adapter, 'get_service') as service:
            for operation, fields in REFUSAL_ARGUMENT_METADATA.items():
                for field in fields:
                    if not field.endswith('_policy'):
                        continue
                    name = 'memory_' + operation
                    for value in ({}, {'unknown': 1}, BASES[field]):
                        with self.subTest(tool=name, field=field, value=value):
                            with self.assertRaises(UnsupportedArgument):
                                getattr(adapter, name)(query='postgres database', **{field: value})
                            with self.assertRaisesRegex(adapter.ToolError, field + ' is not supported'):
                                asyncio.run(adapter.mcp.call_tool(name, {'query': 'postgres database', field: value}))
            service.assert_not_called()

    def test_actual_calls_accept_every_policy_numeric_boundary_without_injecting_defaults(self):
        service = Mock()
        service.dispatch.return_value = {'ok': True}
        with patch.object(adapter, 'get_service', return_value=service):
            for name, fields in ACCEPTED.items():
                for field in fields:
                    node = ARGUMENT_METADATA[name.removeprefix('memory_')][field].to_schema()
                    for key, prop in node['properties'].items():
                        if prop['type'] != 'integer':
                            continue
                        for value in (prop['minimum'], prop['maximum']):
                            policy = {**BASES[field], key: value}
                            asyncio.run(adapter.mcp.call_tool(name, {'query': 'postgres database', field: policy}))
                            self.assertEqual(service.dispatch.call_args.args[1][field], policy)
                        for value in (prop['minimum'] - 1, prop['maximum'] + 1):
                            with self.assertRaises(adapter.ToolError):
                                asyncio.run(adapter.mcp.call_tool(name, {'query': 'postgres database', field: {**BASES[field], key: value}}))

    def test_provider_limit_is_narrowing_not_a_lowered_store_bound(self):
        from palimpsest.store import Store
        # Execute the real Store admission path, with only its search dependency
        # synthetic. A value above provider max must still reach that dependency.
        store = Mock()
        store.search.return_value = []
        self.assertEqual(Store.search_hybrid(store, 'synthetic', limit=21), [])
        self.assertEqual(store.search.call_args.kwargs['limit'], 84)
        self.assertEqual(tools()['memory_search_hybrid'].inputSchema['properties']['limit']['maximum'], 20)
        self.assertEqual(tools()['memory_retrieval_attribution'].inputSchema['properties']['limit']['maximum'], 20)
        with patch.object(adapter, 'get_service') as service:
            for name in ('memory_search_hybrid', 'memory_retrieval_attribution'):
                with self.assertRaises(adapter.ToolError):
                    asyncio.run(adapter.mcp.call_tool(name, {'query': 'synthetic', 'limit': 21}))
            service.assert_not_called()

        from evaluation.offline import ACTOR, fixture_service, isolated_environment
        with isolated_environment(), fixture_service() as runtime:
            for limit in (21, 1000):
                self.assertEqual(runtime.research._configured_hybrid_search('synthetic', limit=limit, principal=ACTOR), [])
            with self.assertRaises(ValueError):
                runtime.research._configured_hybrid_search('synthetic', limit=1001, principal=ACTOR)
            with patch.object(runtime.store, 'search', wraps=runtime.store.search) as search:
                runtime.dispatch('retrieval_attribution', {'query': 'synthetic', 'limit': 21}, principal=ACTOR)
                self.assertEqual(search.call_args.kwargs['limit'], 21)

    def test_recursive_reviewed_narrowing_requires_exact_values_and_goes_stale(self):
        name, field, key = 'memory_search_hybrid', 'relationship_policy', 'properties.max_hops.maximum'
        schema = copy.deepcopy(tools()[name].inputSchema)
        value_branch(schema['properties'][field])['properties']['max_hops']['maximum'] = 2
        allowance = {name: {field: {key: (2, 3, 'synthetic explicit provider narrowing sentinel')}}}
        tool = {'name': name, 'parameters': schema}
        with patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', allowance):
            self.assertTrue(check_mcp_type_parity([tool], REGISTRY).ok)
            value_branch(schema['properties'][field])['properties']['max_hops']['maximum'] = 1
            self.assertFalse(check_mcp_type_parity([tool], REGISTRY).ok)
            value_branch(schema['properties'][field])['properties']['max_hops']['maximum'] = 3
            self.assertFalse(check_mcp_type_parity([tool], REGISTRY).ok)

    def test_recursive_schema_valued_additional_properties_and_outer_default(self):
        from adapters.contract_parity import _schema_differences
        expected = {'type': 'object', 'additionalProperties': {'type': 'string', 'pattern': '^a$'}}
        wrong = {'type': 'object', 'additionalProperties': {'type': 'string'}}
        self.assertEqual(list(_schema_differences(wrong, expected)), [('additionalProperties.pattern', None, '^a$')])
        nullable = {'anyOf': [{'type': 'boolean'}, {'type': 'null'}], 'default': False}
        self.assertEqual(list(_schema_differences(nullable, {'type': 'boolean', 'default': False})), [])
        nullable['default'] = True
        self.assertEqual(list(_schema_differences(nullable, {'type': 'boolean', 'default': False})), [('default', True, False)])

    def test_public_mcp_only_working_limit_matches_real_store_admission(self):
        from evaluation.offline import fixture_service, isolated_environment
        with isolated_environment(), fixture_service() as service:
            schema = tools()['memory_working_get'].inputSchema['properties']['limit']
            self.assertEqual((schema['minimum'], schema['maximum'], schema['default']), (1, 1000, 20))
            for limit in (1, 1000):
                self.assertEqual(service.store.working_memory_get('synthetic', limit), [])
            for limit in (0, 1001):
                with self.assertRaises(ValueError):
                    service.store.working_memory_get('synthetic', limit)
                with patch.object(adapter, 'get_service') as dispatch:
                    with self.assertRaises(adapter.ToolError):
                        asyncio.run(adapter.mcp.call_tool('memory_working_get', {'session_id': 'synthetic', 'limit': limit}))
                    dispatch.assert_not_called()

    def test_real_service_keeps_contextual_policy_validation_authoritative(self):
        from evaluation.offline import ACTOR, fixture_service, isolated_environment
        with isolated_environment(), fixture_service() as service:
            class BoundService:
                def dispatch(_, operation, arguments):
                    return service.dispatch(operation, arguments, principal=ACTOR)
            with patch.object(adapter, 'get_service', return_value=BoundService()):
                # Structurally valid, but lacks the mandatory database context.
                with self.assertRaisesRegex(adapter.ToolError, 'ambiguous expansion'):
                    asyncio.run(adapter.mcp.call_tool('memory_search_hybrid', {
                        'query': 'postgres', 'expansion_policy': BASES['expansion_policy']}))
                # Direct wrappers still delegate invalid structure to the server.
                with self.assertRaises(ValueError):
                    adapter.memory_search_hybrid('postgres database', relationship_policy={'max_hops': 4})




@unittest.skipIf(adapter is None, 'MCP extra not installed')
class DiversityNormalizationMcpSchemaTests(unittest.TestCase):
    """Dedicated MCP boundary tests for diversity_policy and normalization_policy.

    Verifies that:
    - Both policies are injected with the full canonical nested schema on
      memory_search and memory_search_hybrid (not bare dict).
    - Malformed policies are refused before dispatch (MCP validation layer).
    - Valid v1/v2/v3 diversity policies and valid normalization policies
      forward unchanged; null and omission are transparent.
    - v3 is explicit opt-in; v1/v2 defaults are unchanged.
    - Provider explicit exclusions (search_page, context_packet) still refuse.
    """

    def setUp(self):
        self.all_tools = {t.name: t for t in asyncio.run(adapter.mcp.list_tools())}

    def _effective_schema(self, tool_name, field):
        prop = self.all_tools[tool_name].inputSchema['properties'][field]
        branches = [s for s in prop.get('anyOf', [prop]) if s.get('type') != 'null']
        assert len(branches) == 1, (tool_name, field, prop)
        return branches[0]

    # ---- Schema injection ----

    def test_diversity_policy_canonical_schema_injected_on_search_tools(self):
        for tool in ('memory_search', 'memory_search_hybrid'):
            with self.subTest(tool=tool):
                eff = self._effective_schema(tool, 'diversity_policy')
                self.assertFalse(eff.get('additionalProperties', True))
                props = eff.get('properties', {})
                version_enum = props['version'].get('enum', [])
                self.assertIn('result-diversity-v4', version_enum)
                self.assertIn('result-diversity-v3', version_enum)
                self.assertIn('result-diversity-v2', version_enum)
                self.assertIn('result-diversity-v1', version_enum)
                self.assertEqual(props['candidate_limit'].get('minimum'), 1)
                self.assertEqual(props['candidate_limit'].get('maximum'), 256)
                self.assertEqual(props['candidate_limit'].get('default'), 256)
                self.assertEqual(props['relevance_floor'].get('minimum'), 0.5)
                self.assertEqual(props['relevance_floor'].get('maximum'), 1)
                self.assertEqual(props['relevance_floor'].get('default'), 0.5)

    def test_normalization_policy_canonical_schema_injected_on_search_tools(self):
        for tool in ('memory_search', 'memory_search_hybrid'):
            with self.subTest(tool=tool):
                eff = self._effective_schema(tool, 'normalization_policy')
                self.assertFalse(eff.get('additionalProperties', True))
                props = eff.get('properties', {})
                self.assertIn('language', props)
                self.assertIn('terms', props)
                self.assertIn('version', props)
                version_enum = props['version'].get('enum', [])
                self.assertIn('multilingual-normalization-v1', version_enum)
                self.assertIn('multilingual-normalization-v2', version_enum)
                self.assertEqual(props['terms'].get('minItems'), 1)
                self.assertEqual(props['terms'].get('maxItems'), 3)
                required = sorted(eff.get('required', []))
                self.assertIn('language', required)
                self.assertIn('terms', required)

    def test_diversity_policy_nullable_not_required(self):
        for tool in ('memory_search', 'memory_search_hybrid'):
            with self.subTest(tool=tool):
                t = self.all_tools[tool]
                prop = t.inputSchema['properties']['diversity_policy']
                self.assertIn({'type': 'null'}, prop.get('anyOf', []))
                self.assertIsNone(prop.get('default'))
                self.assertNotIn('diversity_policy', t.inputSchema.get('required', []))

    def test_normalization_policy_nullable_not_required(self):
        for tool in ('memory_search', 'memory_search_hybrid'):
            with self.subTest(tool=tool):
                t = self.all_tools[tool]
                prop = t.inputSchema['properties']['normalization_policy']
                self.assertIn({'type': 'null'}, prop.get('anyOf', []))
                self.assertIsNone(prop.get('default'))
                self.assertNotIn('normalization_policy', t.inputSchema.get('required', []))

    # ---- Malformed-policy refusal before dispatch ----

    def test_malformed_diversity_policy_refused_before_dispatch(self):
        invalid = [
            {'version': 'result-diversity-future'},
            {'version': 'result-diversity-v3', 'candidate_limit': 0},
            {'version': 'result-diversity-v3', 'candidate_limit': 257},
            {'version': 'result-diversity-v3', 'candidate_limit': 1.5},
            {'version': 'result-diversity-v3', 'relevance_floor': 0.4},
            {'version': 'result-diversity-v3', 'relevance_floor': 1.1},
            {'version': 'result-diversity-v3', 'unknown_key': True},
        ]
        with patch.object(adapter, 'get_service') as service:
            for tool in ('memory_search', 'memory_search_hybrid'):
                for value in invalid:
                    with self.subTest(tool=tool, value=value):
                        with self.assertRaises(adapter.ToolError):
                            asyncio.run(adapter.mcp.call_tool(
                                tool, {'query': 'cedar backup', 'diversity_policy': value}))
            service.assert_not_called()

    def test_malformed_normalization_policy_refused_before_dispatch(self):
        invalid = [
            {'language': 'fr'},
            {'terms': ['cafe']},
            {'language': 'fr', 'terms': []},
            {'language': 'fr', 'terms': ['a', 'b', 'c', 'd']},
            {'language': 'fr', 'terms': [7]},
            {'language': 'fr', 'terms': ['cafe'], 'unknown': True},
            {'language': 'fr', 'terms': ['cafe'], 'version': 'bad-version'},
        ]
        with patch.object(adapter, 'get_service') as service:
            for tool in ('memory_search', 'memory_search_hybrid'):
                for value in invalid:
                    with self.subTest(tool=tool, value=value):
                        with self.assertRaises(adapter.ToolError):
                            asyncio.run(adapter.mcp.call_tool(
                                tool, {'query': 'cedar backup', 'normalization_policy': value}))
            service.assert_not_called()

    # ---- Valid policy forwarding ----

    def test_valid_diversity_policies_forward_unchanged(self):
        service = Mock()
        service.dispatch.return_value = {'results': []}
        with patch.object(adapter, 'get_service', return_value=service):
            for tool, op in (('memory_search', 'search'), ('memory_search_hybrid', 'search_hybrid')):
                for policy in (
                    {'version': 'result-diversity-v1'},
                    {'version': 'result-diversity-v2'},
                    {'version': 'result-diversity-v3'},
                    {'version': 'result-diversity-v4'},
                    {'version': 'result-diversity-v4', 'candidate_limit': 1},
                    {'version': 'result-diversity-v4', 'candidate_limit': 256},
                    {'version': 'result-diversity-v4', 'relevance_floor': 0.5},
                    {'version': 'result-diversity-v4', 'relevance_floor': 1},
                    {'version': 'result-diversity-v3', 'candidate_limit': 1},
                    {'version': 'result-diversity-v3', 'candidate_limit': 256},
                    {'version': 'result-diversity-v3', 'relevance_floor': 0.5},
                    {'version': 'result-diversity-v3', 'relevance_floor': 1},
                ):
                    with self.subTest(tool=tool, policy=policy):
                        asyncio.run(adapter.mcp.call_tool(
                            tool, {'query': 'cedar backup', 'diversity_policy': policy}))
                        forwarded = service.dispatch.call_args.args[1]
                        self.assertEqual(forwarded['diversity_policy'], policy)

    def test_diversity_null_and_omission_not_forwarded(self):
        service = Mock()
        service.dispatch.return_value = {'results': []}
        with patch.object(adapter, 'get_service', return_value=service):
            for tool in ('memory_search', 'memory_search_hybrid'):
                asyncio.run(adapter.mcp.call_tool(tool, {'query': 'cedar backup'}))
                self.assertNotIn('diversity_policy', service.dispatch.call_args.args[1])
                asyncio.run(adapter.mcp.call_tool(
                    tool, {'query': 'cedar backup', 'diversity_policy': None}))
                self.assertNotIn('diversity_policy', service.dispatch.call_args.args[1])

    def test_v3_is_explicit_opt_in_v1v2_default_unchanged(self):
        from palimpsest.result_diversity import validate_policy, VERSION, MODIFIER_VERSION
        self.assertEqual(VERSION, 'result-diversity-v2')
        self.assertNotEqual(VERSION, MODIFIER_VERSION)
        default_policy = validate_policy({}, 5)
        self.assertEqual(default_policy['version'], 'result-diversity-v2')
        v3_policy = validate_policy({'version': MODIFIER_VERSION}, 5)
        self.assertEqual(v3_policy['version'], MODIFIER_VERSION)

    # ---- Provider explicit exclusions preserved ----

    def test_search_page_diversity_still_refused(self):
        # search_page does not expose diversity_policy in its MCP schema;
        # the StrictFastMCP unknown-field check rejects it before dispatch.
        with patch.object(adapter, 'get_service') as service:
            with self.assertRaises(adapter.ToolError):
                asyncio.run(adapter.mcp.call_tool(
                    'memory_search_page',
                    {'query': 'postgres database',
                     'diversity_policy': {'version': 'result-diversity-v2'}}))
            service.assert_not_called()

    def test_context_packet_does_not_expose_diversity_policy(self):
        context_tool = self.all_tools['memory_context_packet']
        self.assertNotIn('diversity_policy',
                         context_tool.inputSchema.get('properties', {}))

    # ---- Bounds/defaults sentinel: drift detection ----

    def test_diversity_policy_candidate_limit_drift_detected(self):
        import copy
        schema = copy.deepcopy(self.all_tools['memory_search_hybrid'].inputSchema)
        value_branch(schema['properties']['diversity_policy'])['properties']['candidate_limit']['maximum'] = 999
        report = check_mcp_type_parity(
            [{'name': 'memory_search_hybrid', 'parameters': schema}], REGISTRY)
        self.assertFalse(report.ok)
        gaps = report.undocumented_gaps.get('memory_search_hybrid', {})
        self.assertTrue(any('candidate_limit' in k or 'candidate_limit' in str(v)
                            for k, v in gaps.items()),
                        f'Expected candidate_limit gap, got: {gaps}')

    def test_normalization_policy_required_drift_detected(self):
        import copy
        schema = copy.deepcopy(self.all_tools['memory_search'].inputSchema)
        branch = value_branch(schema['properties']['normalization_policy'])
        branch.pop('required', None)
        report = check_mcp_type_parity(
            [{'name': 'memory_search', 'parameters': schema}], REGISTRY)
        self.assertFalse(report.ok)

    def test_diversity_policy_version_enum_drift_detected(self):
        import copy
        schema = copy.deepcopy(self.all_tools['memory_search'].inputSchema)
        value_branch(schema['properties']['diversity_policy'])['properties']['version']['enum'] = ['result-diversity-v2']
        report = check_mcp_type_parity(
            [{'name': 'memory_search', 'parameters': schema}], REGISTRY)
        self.assertFalse(report.ok)


if __name__ == '__main__':
    unittest.main()
