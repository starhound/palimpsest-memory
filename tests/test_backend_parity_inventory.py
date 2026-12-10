"""Runtime registered-schema inventory tests; not behavioral parity tests."""
import unittest

from scripts.backend_parity_inventory import (
    build_inventory,
    full_parity_claim_blockers,
)


class BackendParityInventoryTests(unittest.TestCase):
    def test_same_name_schema_differences_include_types_defaults_and_required(self):
        public = [{"name": "memory_search", "inputSchema": {
            "type": "object", "required": ["query"], "properties": {
                "query": {"type": "string", "description": "SQLite query"},
                "limit": {"type": "integer", "default": 10},
            }}}]
        authority = [{"name": "memory_search", "inputSchema": {
            "type": "object", "required": ["query", "limit"], "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 5},
            }}}]
        report = build_inventory(public_tools=public, authority_tools=authority,
                                 unverified_capabilities=[])
        difference = report["shared_name_contract_differences"][0]
        self.assertEqual(difference["name"], "memory_search")
        self.assertIn("required", difference["differences"])
        self.assertIn("properties.limit.default", difference["differences"])
        self.assertEqual(report["counts"], {
            "public": 1, "authority": 1, "shared": 1,
            "public_only": 0, "authority_only": 0, "contract_differences": 1,
        })

    def test_description_only_difference_is_normalized_away(self):
        report = build_inventory(
            public_tools=[{"name": "same", "inputSchema": {"properties": {
                "x": {"type": "string", "description": "SQLite"}}}}],
            authority_tools=[{"name": "same", "inputSchema": {"properties": {
                "x": {"type": "string", "description": "OpenSearch"}}}}],
            unverified_capabilities=[],
        )
        self.assertEqual(report["shared_name_contract_differences"], [])

    def test_annotation_names_in_properties_and_literal_defaults_are_not_ignored(self):
        public = {"properties": {
            "title": {"type": "string", "description": "tool prose"},
            "nested": {"type": "object", "default": {"description": "old"}},
        }}
        authority = {"properties": {
            "title": {"type": "integer", "description": "different tool prose"},
            "nested": {"type": "object", "default": {"description": "new"}},
        }}
        report = build_inventory(
            public_tools=[{"name": "same", "inputSchema": public}],
            authority_tools=[{"name": "same", "inputSchema": authority}],
            unverified_capabilities=[],
        )
        self.assertEqual([row["differences"] for row in report["shared_name_contract_differences"]], [[
            "properties.nested.default.description", "properties.title.type",
        ]])
        self.assertFalse(report["full_parity_claim_allowed"])

    def test_boolean_defaults_and_enum_values_do_not_match_numeric_values(self):
        public = {"properties": {"x": {"default": False, "enum": [True, {"nested": False}]}}}
        authority = {"properties": {"x": {"default": 0, "enum": [1, {"nested": 0}]}}}
        report = build_inventory(
            public_tools=[{"name": "same", "inputSchema": public}],
            authority_tools=[{"name": "same", "inputSchema": authority}],
            unverified_capabilities=[],
        )
        self.assertEqual([row["differences"] for row in report["shared_name_contract_differences"]], [[
            "properties.x.default", "properties.x.enum",
        ]])
        self.assertFalse(report["full_parity_claim_allowed"])

    def test_empty_surfaces_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "empty"):
            build_inventory(public_tools=[], authority_tools=[{"name": "x", "inputSchema": {}}],
                            unverified_capabilities=[])
        with self.assertRaisesRegex(ValueError, "empty"):
            build_inventory(public_tools=[{"name": "x", "inputSchema": {}}], authority_tools=[],
                            unverified_capabilities=[])

    def test_duplicate_and_invalid_registration_fail_closed(self):
        duplicate = [{"name": "x", "inputSchema": {}}, {"name": "x", "inputSchema": {}}]
        with self.assertRaisesRegex(ValueError, "duplicate"):
            build_inventory(public_tools=duplicate, authority_tools=[{"name": "y", "inputSchema": {}}],
                            unverified_capabilities=[])
        with self.assertRaises(ValueError):
            build_inventory(public_tools=[{"name": "x", "inputSchema": {}}],
                            authority_tools=[{"name": "y"}], unverified_capabilities=[])

    def test_real_registered_surfaces_are_reported(self):
        from scripts.backend_parity_inventory import collect_inventory
        report = collect_inventory()
        self.assertGreater(report["inventory"]["counts"]["public"], 0)
        self.assertGreater(report["inventory"]["counts"]["authority"], 0)
        self.assertTrue(report["inventory"]["public_tool_names"])
        self.assertTrue(report["inventory"]["authority_tool_names"])
        self.assertTrue(report["test_matrix"])
        self.assertFalse(report["full_parity_claim_allowed"])

    def test_association_and_sequence_publish_matching_input_contracts(self):
        from scripts.backend_parity_inventory import collect_inventory

        report = collect_inventory()
        required = {'memory_bsc_association_recall', 'memory_bsc_sequence_recall'}
        literal = {'memory_bsc_put_association', 'memory_bsc_query_association',
                   'memory_bsc_put_sequence', 'memory_bsc_query_sequence'}
        for lane, expected in (('inventory', required), ('opt_in_authority_inventory', required | literal)):
            inventory = report[lane]
            with self.subTest(lane=lane):
                self.assertTrue(expected <= set(inventory['public_tool_names']))
                self.assertTrue(expected <= set(inventory['authority_tool_names']))
                differences = {row['name']: row['differences'] for row in inventory['shared_name_contract_differences']
                               if row['name'] in expected}
                self.assertEqual(differences, {})
        self.assertFalse(report['full_parity_claim_allowed'])

    def test_behavior_claim_remains_blocked(self):
        report = build_inventory(
            public_tools=[{"name": "x", "inputSchema": {}}],
            authority_tools=[{"name": "x", "inputSchema": {}}],
            unverified_capabilities=["runtime_behavior"],
        )
        self.assertFalse(report["full_parity_claim_allowed"])
        self.assertIn("unverified capability: runtime_behavior", full_parity_claim_blockers(report))

    def test_opt_in_authority_schemas_are_discovered_separately(self):
        from unittest.mock import patch

        from scripts.backend_parity_inventory import collect_inventory

        with patch('palimpsest.native_search_backends.NativeOpenSearchVectorStore._request',
                   side_effect=AssertionError('inventory must not contact OpenSearch')):
            report = collect_inventory()
        default = set(report['inventory']['authority_tool_names'])
        enabled = report['opt_in_authority_inventory']
        for name in ('source_documents', 'source_document', 'source_sync_status', 'memory_bsc_put_sequence',
                     'memory_retrieve_with_attribution', 'memory_search_hybrid_page',
                     'memory_select_retained_revision', 'memory_select_correction_edge'):
            self.assertNotIn(name, default)
            self.assertIn(name, enabled['authority_tool_names'])
        self.assertTrue(default.issubset(enabled['authority_tool_names']))
        self.assertNotIn('source_sync_history', default)
        self.assertIn('source_sync_history', enabled['authority_tool_names'])
        self.assertIn('authority-only tool: source_sync_history', report['full_parity_claim_blockers'])
        for inventory, opt_in in ((report['inventory'], False), (enabled, True)):
            search = next(row for row in inventory['shared_name_contract_differences']
                          if row['name'] == 'memory_search_hybrid')
            properties = search['authority_schema']['properties']
            for name in ('relationship_policy', 'typo_policy'):
                self.assertEqual(name in properties, opt_in)
                if opt_in:
                    policy = properties[name]
                    self.assertIsNone(policy['default'])
                    self.assertEqual({variant['type'] for variant in policy['anyOf']}, {'object', 'null'})
        self.assertFalse(report['full_parity_claim_allowed'])


def load_tests(_loader, _tests, _pattern):
    return unittest.defaultTestLoader.loadTestsFromTestCase(BackendParityInventoryTests)
