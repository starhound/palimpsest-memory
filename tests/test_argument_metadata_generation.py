"""Canonical metadata drives the actual 43-tool provider artifact, offline."""
from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import subprocess
import sys
import unittest

from adapters import context_schema as schema
from contracts import operations


class ArgumentMetadataGenerationTests(unittest.TestCase):
    def test_every_advertised_schema_comes_from_typed_canonical_metadata(self):
        for tool in schema.generate_hermes_tools():
            operation = schema.canonical_operation(tool['name'])
            for name, actual in tool['parameters']['properties'].items():
                with self.subTest(operation=operation, argument=name):
                    refused = name in schema.REFUSAL_FIELDS.get(tool['name'], ())
                    self.assertEqual(actual, operations.argument_schema(operation, name, refused=refused))

    def test_real_generation_uses_changed_canonical_type_and_bounds(self):
        metadata = dict(operations.ARGUMENT_METADATA)
        metadata['set_uncertainty'] = dict(metadata['set_uncertainty'])
        metadata['set_uncertainty']['confidence'] = operations.Argument(
            'integer', (('minimum', 0), ('maximum', 7)))
        tools = schema.generate_hermes_tools(argument_metadata=metadata)
        actual = next(t for t in tools if t['name'] == 'memory_set_uncertainty')
        self.assertEqual(actual['parameters']['properties']['confidence'],
                         {'type': 'integer', 'minimum': 0, 'maximum': 7})
        self.assertNotEqual(schema.generated_source(argument_metadata=metadata), schema.checked_in_source())

    def test_missing_canonical_metadata_is_not_hidden_by_exclusions(self):
        metadata = dict(operations.ARGUMENT_METADATA)
        metadata['remember'] = dict(metadata['remember'])
        del metadata['remember']['content']
        with self.assertRaisesRegex(ValueError, 'metadata.*remember.*content'):
            schema.generate_hermes_tools(argument_metadata=metadata)

    def test_presentation_has_names_but_no_duplicate_schema_definitions(self):
        for tool in schema._TOOL_PRESENTATION:
            self.assertIsInstance(tool['arguments'], tuple)
            self.assertNotIn('parameters', tool)

    def test_nested_metadata_and_returned_schemas_are_independent(self):
        original = operations.argument_schema('search_hybrid', 'relationship_policy')
        changed = operations.argument_schema('search_hybrid', 'relationship_policy')
        changed['properties']['max_hops']['maximum'] = 999
        self.assertEqual(operations.argument_schema('search_hybrid', 'relationship_policy'), original)
        with self.assertRaises(TypeError):
            operations.ARGUMENT_METADATA['health'] = {}
        with self.assertRaises(TypeError):
            operations.ARGUMENT_METADATA['remember']['content'] = operations.Argument('integer')
        with self.assertRaises(FrozenInstanceError):
            operations.ARGUMENT_METADATA['remember']['content'].type = 'integer'

    def test_mutable_or_untyped_constraint_nodes_fail_closed(self):
        for constraints in (
            [('minimum', 1)],
            (['minimum', 1],),
            (('items', {'type': 'string'}),),
            (('enum', ['active']),),
            (('properties', (['name', operations.Argument('string')],)),),
            (('minimum', True),),
        ):
            with self.subTest(constraints=constraints):
                with self.assertRaises(TypeError):
                    operations.Argument('integer', constraints)

    def test_policy_bounds_match_actual_runtime_validators(self):
        from palimpsest import relationship_policy, typo_fallback, query_expansion
        policies = (
            ('relationship_policy', relationship_policy, {},
             relationship_policy.validate_policy),
            ('typo_policy', typo_fallback, {'terms': ['postgres']},
             lambda value: typo_fallback.validate_policy(value, 'postgres database', 5)),
            ('expansion_policy', query_expansion,
             {'version': query_expansion.VERSION, 'aliases': ['postgres-engine']},
             lambda value: query_expansion.validate_policy(value, 'postgres database', 5)),
        )
        for name, implementation, base, validate in policies:
            properties = operations.argument_schema('search_hybrid', name)['properties']
            normalized = validate(base)
            for key, maximum in implementation.MAXIMA.items():
                with self.subTest(policy=name, bound=key):
                    bound = properties[key]
                    self.assertEqual(bound['maximum'], maximum)
                    self.assertEqual(normalized[key], implementation.DEFAULTS[key])
                    if 'default' in bound:
                        self.assertEqual(bound['default'], implementation.DEFAULTS[key])
                    for value in (bound['minimum'], bound['maximum']):
                        self.assertEqual(validate({**base, key: value})[key], value)
                    for value in (bound['minimum'] - 1, bound['maximum'] + 1, True, 1.5, '1'):
                        with self.assertRaises(ValueError):
                            validate({**base, key: value})

    def test_standalone_generated_bytes_are_deterministic_across_hash_seeds(self):
        outputs = []
        for seed in ('1', '2', '73'):
            result = subprocess.run(
                [sys.executable, '-c',
                 'from adapters.context_schema import generated_source; print(generated_source(), end="")'],
                cwd=Path(__file__).resolve().parents[1],
                env=dict(os.environ, PYTHONHASHSEED=seed),
                capture_output=True, timeout=15, check=True)
            outputs.append(result.stdout)
        self.assertEqual(outputs[0], schema.checked_in_source().encode())
        self.assertTrue(all(output == outputs[0] for output in outputs))

    def test_refusal_metadata_is_separate_from_accepted_contract(self):
        self.assertNotIn('typo_policy', operations.REGISTRY['context_packet'].args)
        with self.assertRaisesRegex(ValueError, 'metadata'):
            operations.argument_schema('context_packet', 'typo_policy')
        refusal = operations.argument_schema('context_packet', 'typo_policy', refused=True)
        accepted = operations.argument_schema('search_hybrid', 'typo_policy')
        self.assertEqual(refusal, accepted)
        refusal['properties']['terms']['items']['pattern'] = 'changed'
        self.assertNotEqual(refusal, operations.argument_schema('search_hybrid', 'typo_policy'))

    def test_permissions_required_optional_and_generated_bytes_are_unchanged(self):
        self.assertEqual(schema.generated_source(), schema.checked_in_source())
        for tool in schema.generate_hermes_tools():
            spec = operations.REGISTRY[schema.canonical_operation(tool['name'])]
            self.assertEqual(tool['parameters'].get('required', []), sorted(spec.required))
            self.assertEqual(tool['annotations']['readOnlyHint'], not spec.mutating)
            self.assertFalse(tool['parameters']['additionalProperties'])


if __name__ == '__main__':
    unittest.main()
