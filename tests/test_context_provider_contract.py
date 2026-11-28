"""Hermes schema artifact/dispatch parity; no installed Hermes or network."""
import ast
import copy
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import types
import typing
import unittest
from dataclasses import replace
from unittest.mock import patch

from adapters import context_schema as schema
from contracts.operations import REGISTRY, validate, UnsupportedArgument
from tests.test_hermes_provider_isolation import load_provider


def example_value(spec):
    if 'enum' in spec:
        return spec['enum'][0]
    kind = spec['type']
    if kind == 'object':
        return {k: example_value(v) for k, v in spec.get('properties', {}).items()}
    if kind == 'array':
        return [example_value(spec['items'])]
    if kind == 'integer':
        return spec.get('default', spec.get('minimum', 1))
    return {'string': 'example', 'number': 0.5, 'boolean': True}[kind]


class GeneratedProviderContractTests(unittest.TestCase):
    def setUp(self):
        self.module = load_provider()
        self.provider = self.module.PalimpsestProvider()

    def mcp_adapter(self):
        try:
            from adapters import palimpsest_mcp
        except ImportError as exc:
            self.skipTest(f'optional MCP extra unavailable: {exc}')
        return palimpsest_mcp

    def test_checked_in_artifact_is_generated_and_deterministic(self):
        generated = schema.generate_hermes_tools(REGISTRY)
        self.assertEqual(generated, schema.generate_hermes_tools(dict(reversed(list(REGISTRY.items())))))
        self.assertEqual(self.module.TOOLS, generated)
        self.assertEqual(schema.generated_source(), schema.checked_in_source())

    def test_canonical_required_and_classification_drive_generation(self):
        changed = dict(REGISTRY)
        changed['health'] = replace(changed['health'], mutating=True, permission='write')
        tools = {t['name']: t for t in schema.generate_hermes_tools(changed)}
        self.assertFalse(tools['memory_health']['annotations']['readOnlyHint'])
        changed['remember'] = replace(changed['remember'], required=frozenset({'content', 'source', 'category'}))
        tools = {t['name']: t for t in schema.generate_hermes_tools(changed)}
        self.assertEqual(tools['memory_remember']['parameters']['required'], ['category', 'content', 'source'])

    def test_real_generator_check_cli_is_deterministic_across_hash_seeds(self):
        # Standard unittest discovery (including existing CI) exercises the real
        # generator entry point, not just an in-process schema approximation.
        for seed in ('1', '2'):
            checked = subprocess.run(
                [sys.executable, '-m', 'adapters.context_schema', '--check'],
                cwd=Path(__file__).resolve().parents[1],
                env=dict(os.environ, PYTHONHASHSEED=seed),
                capture_output=True, text=True, timeout=15)
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertEqual(checked.stdout.strip(), 'Hermes contract parity: 46 existing tools')

    def test_new_canonical_field_requires_explicit_surface_decision(self):
        changed = dict(REGISTRY)
        changed['health'] = replace(changed['health'], args=frozenset({'new_option'}))
        with self.assertRaisesRegex(ValueError, 'unreviewed'):
            schema.generate_hermes_tools(changed)

    def test_parameter_types_and_required_fields_match_existing_mcp_signatures(self):
        mcp = self.mcp_adapter()
        def check_type(spec, annotation):
            origin = typing.get_origin(annotation)
            if origin is typing.Annotated:
                return check_type(spec, typing.get_args(annotation)[0])
            if origin in (typing.Union, types.UnionType):
                annotation = next(t for t in typing.get_args(annotation) if t is not type(None))
                return check_type(spec, annotation)
            if origin is typing.Literal:
                values = typing.get_args(annotation)
                self.assertEqual(set(spec['enum']), set(values))
                return check_type(spec, type(values[0]))
            self.assertEqual(spec['type'], {str: 'string', int: 'integer', float: 'number',
                                           bool: 'boolean', dict: 'object', list: 'array'}[origin or annotation])
            if origin is list:
                check_type(spec['items'], typing.get_args(annotation)[0])
            if origin is dict and spec.get('additionalProperties'):
                check_type(spec['additionalProperties'], typing.get_args(annotation)[1])
        for tool in self.module.TOOLS:
            wrapper = getattr(mcp, tool['name'])
            params = inspect.signature(wrapper).parameters
            annotations = inspect.get_annotations(wrapper, eval_str=True)
            for field, prop in tool['parameters']['properties'].items():
                with self.subTest(tool=tool['name'], field=field):
                    check_type(prop, annotations[field])
                    self.assertEqual(field in tool['parameters'].get('required', []),
                                     params[field].default is inspect.Parameter.empty)

    def test_exact_surface_exclusions_and_clarification_mapping(self):
        tools = schema.generate_hermes_tools(REGISTRY)
        self.assertEqual(len(tools), 46)  # 45 prior tools + explicit correction batch
        self.assertEqual(schema.canonical_operation('memory_clarification'), 'enqueue_clarification')
        remember = next(t for t in tools if t['name'] == 'memory_remember')
        self.assertFalse({'owner_agent', 'owner_deployment'} & remember['parameters']['properties'].keys())
        packet = next(t for t in tools if t['name'] == 'memory_context_packet')
        self.assertEqual(set(packet['parameters']['properties']),
                         REGISTRY['context_packet'].args | {'typo_policy'})
        self.assertFalse(packet['annotations']['readOnlyHint'])
        self.assertEqual(packet['parameters']['properties']['budget']['minimum'], 1)
        self.assertEqual(packet['parameters']['properties']['budget']['default'], 2000)
        self.assertFalse(next(t for t in tools if t['name'] == 'memory_retrieval_attribution')['annotations']['readOnlyHint'])

    def test_explicit_correction_batch_has_bounded_manifest_and_mutation_hint(self):
        tools = schema.generate_hermes_tools(REGISTRY)
        tool = next(t for t in tools if t['name'] == 'memory_correction_batch')
        self.assertFalse(tool['annotations']['readOnlyHint'])
        fields = tool['parameters']['properties']
        self.assertEqual(set(fields), {'source_turn_id', 'items', 'confirmed',
                                       'review_hash', 'request_id'})
        self.assertEqual(tool['parameters']['required'], ['items', 'source_turn_id'])
        self.assertFalse(tool['parameters']['additionalProperties'])
        self.assertEqual((fields['items']['minItems'], fields['items']['maxItems']), (2, 20))
        item = fields['items']['items']
        self.assertFalse(item['additionalProperties'])
        self.assertEqual(set(item['required']),
                         {'target_id', 'replacement', 'replacement_sha256'})

    def test_every_advertised_field_reaches_actual_mcp_wrapper_and_contract(self):
        mcp = self.mcp_adapter()
        calls = []
        class ServiceProbe:
            def dispatch(self, operation, args):
                validate(operation, args)
                calls.append((operation, args))
                return {'ok': True}
        with patch.object(mcp, 'get_service', return_value=ServiceProbe()):
            for tool in self.module.TOOLS:
                name = tool['name']
                wrapper = getattr(mcp, name)
                signature = inspect.signature(wrapper)
                properties = tool['parameters']['properties']
                for field in properties:
                    self.assertIn(field, signature.parameters, (name, field))
                args = {key: example_value(value) for key, value in properties.items()}
                # Refusal fields must reject explicitly, not get silently dropped.
                refusals = schema.REFUSAL_FIELDS.get(name, frozenset())
                accepted = {k: v for k, v in args.items() if k not in refusals}
                for field in refusals:
                    with self.subTest(tool=name, refused=field):
                        with self.assertRaises((UnsupportedArgument, ValueError)):
                            wrapper(**{**accepted, field: args[field]})
                before = len(calls)
                wrapper(**accepted)
                self.assertEqual(len(calls), before + 1, name)
                operation, dispatched = calls[-1]
                self.assertEqual(operation, schema.canonical_operation(name))
                for field, value in accepted.items():
                    self.assertEqual(dispatched[field], value, (name, field))

    def test_dispatch_rejects_unadvertised_missing_and_server_owned_args(self):
        calls = []
        self.provider._call = lambda *a, **k: calls.append(a) or {'ok': True}
        for args in ({'content': 'x'}, {'content': 'x', 'source': 't', 'owner_agent': 'attacker'},
                     {'content': 'x', 'source': 't', 'unexpected': True}, []):
            with self.subTest(args=args):
                self.assertIn('error', json.loads(self.provider.handle_tool_call('memory_remember', args)))
        self.assertEqual(calls, [])

    def test_privileged_canonical_read_cannot_gain_evaluation_access(self):
        for permission in ('admin', 'write', 'diagnostic'):
            changed = dict(REGISTRY)
            changed['health'] = replace(changed['health'], permission=permission)
            tree = ast.parse(schema.generated_source(changed))
            assignment = next(node for node in tree.body if isinstance(node, ast.Assign)
                              and any(isinstance(target, ast.Name) and target.id == '_EVALUATION_READ_TOOLS'
                                      for target in node.targets))
            reads = ast.literal_eval(assignment.value.args[0])
            self.assertNotIn('memory_health', reads, permission)

    def test_schemas_are_deep_copied(self):
        tools = self.provider.get_tool_schemas()
        tools[0]['parameters']['properties'].clear()
        self.assertNotEqual(tools, self.provider.get_tool_schemas())

    def test_drift_detects_type_required_description_and_policy_changes(self):
        for mutate in (
            lambda t: t['parameters']['properties']['id'].update(type='integer'),
            lambda t: t['parameters'].update(required=[]),
            lambda t: t.update(description='wrong'),
            lambda t: t['annotations'].update(readOnlyHint=False),
        ):
            tools = copy.deepcopy(self.module.TOOLS)
            mutate(tools[0])
            self.assertFalse(schema.check_schema_drift(tools, REGISTRY, {}).ok)

    def test_read_only_policy_preserves_existing_narrow_allowlist(self):
        self.provider.read_only = True
        calls = []
        self.provider._call = lambda *a, **k: calls.append(a) or {'ok': True}
        for tool in self.module.TOOLS:
            name = tool['name']
            args = {k: example_value(tool['parameters']['properties'][k])
                    for k in tool['parameters'].get('required', [])}
            response = json.loads(self.provider.handle_tool_call(name, args))
            if name in schema.EVALUATION_READ_TOOLS:
                self.assertNotIn('error', response, name)
            else:
                self.assertEqual(response['error'], 'evaluation provider is read-only', name)


if __name__ == '__main__':
    unittest.main()
