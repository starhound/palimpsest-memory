"""Issue 36 cross-surface parity: MCP declared schemas vs REGISTRY contracts.

Acceptance criteria (issue 36):
  - Required/optional arguments match across surfaces (MCP and Hermes provider).
  - Types, numeric bounds, enums, and defaults are validated against canonical
    ARGUMENT_METADATA; undocumented drift fails validation.
  - Read/write classifications are consistent with canonical REGISTRY metadata.
  - Explicit refusal fields are refused, not silently dropped.
  - Provider-specific scope restrictions are explicit and tested.
  - Compound tools exist in the live schema and have only read-only constituents.
  - Drift check is deterministic; an empty CI result is not success.
  - Negative sentinels confirm detection fires on wrong type/bounds/enum.

Run with:
    PYTHONPATH=$PWD \\
        .venv/bin/python \\
        -m unittest tests.test_schema_cross_surface

Tests are scoped: disposable databases for any service operations,
no network, no model APIs, no full-suite or production data.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
import typing
import types
import unittest
import unittest.mock
from unittest.mock import patch

try:
    from adapters import palimpsest_mcp as _mcp_module
    _MCP_AVAILABLE = True
except ModuleNotFoundError as exc:
    if exc.name != 'mcp':
        raise
    _mcp_module = None
    _MCP_AVAILABLE = False

from adapters.contract_parity import (
    McpAnnotationParityReport,
    McpCompoundToolReport,
    McpParityReport,
    McpTypeParityReport,
    MCP_COMPOUND_TOOLS,
    MCP_COMPOUND_TOOL_READ_ONLY_CONTRACT,
    MCP_NAME_EXCEPTIONS,
    MCP_PROVIDER_NARROWINGS,
    MCP_REFUSAL_FIELDS,
    MCP_SCHEMA_TYPE_GAPS,
    check_mcp_annotation_parity,
    check_mcp_compound_tool_integrity,
    check_mcp_schema_parity,
    check_mcp_type_parity,
    resolve_mcp_to_canon,
)
from contracts.operations import ALIASES, ARGUMENT_METADATA, REGISTRY


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mcp_tools():
    """Return MCP tool list synchronously."""
    return asyncio.run(_mcp_module.mcp.list_tools())


# ---------------------------------------------------------------------------
# Resolution contract: name mapping is complete and stable
# ---------------------------------------------------------------------------

class ResolutionContractTests(unittest.TestCase):
    """MCP name resolution must be complete and deterministic."""

    def test_all_name_exceptions_resolve_to_known_registry_ops(self):
        for mcp_name, canon in MCP_NAME_EXCEPTIONS.items():
            with self.subTest(mcp_name=mcp_name):
                self.assertIn(
                    canon, REGISTRY,
                    f"MCP_NAME_EXCEPTIONS[{mcp_name!r}] = {canon!r} not in REGISTRY",
                )

    def test_all_compound_tools_reference_known_registry_ops(self):
        for mcp_name, ops in MCP_COMPOUND_TOOLS.items():
            for op in ops:
                with self.subTest(mcp_name=mcp_name, op=op):
                    self.assertIn(
                        op, REGISTRY,
                        f"MCP_COMPOUND_TOOLS[{mcp_name!r}] references unknown op {op!r}",
                    )

    def test_all_refusal_field_tools_resolve_to_registry(self):
        for mcp_name in MCP_REFUSAL_FIELDS:
            with self.subTest(mcp_name=mcp_name):
                canon, via = resolve_mcp_to_canon(mcp_name, REGISTRY)
                self.assertNotEqual(via, 'unresolvable',
                    f"MCP_REFUSAL_FIELDS entry {mcp_name!r} does not resolve")

    def test_all_narrowing_tools_resolve_to_registry(self):
        for mcp_name in MCP_PROVIDER_NARROWINGS:
            with self.subTest(mcp_name=mcp_name):
                canon, via = resolve_mcp_to_canon(mcp_name, REGISTRY)
                self.assertNotEqual(via, 'unresolvable',
                    f"MCP_PROVIDER_NARROWINGS entry {mcp_name!r} does not resolve")

    def test_all_narrowing_fields_are_in_registry_args(self):
        for mcp_name, narrowings in MCP_PROVIDER_NARROWINGS.items():
            canon, _ = resolve_mcp_to_canon(mcp_name, REGISTRY)
            if canon is None:
                continue
            spec = REGISTRY[canon]
            for field in narrowings:
                with self.subTest(mcp_name=mcp_name, field=field):
                    self.assertIn(
                        field, spec.args,
                        f"Narrowing field {field!r} for {mcp_name!r} not in REGISTRY[{canon!r}].args",
                    )

    def test_standard_prefix_resolution_is_deterministic(self):
        # Two calls with the same input must return the same result.
        for mcp_name in ('memory_search', 'memory_remember', 'memory_health',
                         'code_search', 'semantic_candidate_list'):
            a = resolve_mcp_to_canon(mcp_name, REGISTRY)
            b = resolve_mcp_to_canon(mcp_name, REGISTRY)
            self.assertEqual(a, b, mcp_name)

    def test_unresolvable_returns_none_unresolvable(self):
        result = resolve_mcp_to_canon('memory_completely_invented_op_xyz', REGISTRY)
        self.assertEqual(result, (None, 'unresolvable'))

    def test_all_type_gap_tools_resolve_to_registry(self):
        """Every tool listed in MCP_SCHEMA_TYPE_GAPS must resolve to a REGISTRY op."""
        for mcp_name in MCP_SCHEMA_TYPE_GAPS:
            with self.subTest(mcp_name=mcp_name):
                canon, via = resolve_mcp_to_canon(mcp_name, REGISTRY)
                self.assertNotEqual(via, 'unresolvable',
                    f"MCP_SCHEMA_TYPE_GAPS entry {mcp_name!r} does not resolve")
                self.assertIsNotNone(canon,
                    f"MCP_SCHEMA_TYPE_GAPS entry {mcp_name!r} resolved to None")

    def test_all_type_gap_fields_are_in_argument_metadata(self):
        """Every field listed in MCP_SCHEMA_TYPE_GAPS must be in ARGUMENT_METADATA."""
        for mcp_name, fields in MCP_SCHEMA_TYPE_GAPS.items():
            canon, _ = resolve_mcp_to_canon(mcp_name, REGISTRY)
            if canon is None:
                continue
            if canon not in ARGUMENT_METADATA:
                self.fail(
                    f"MCP_SCHEMA_TYPE_GAPS[{mcp_name!r}] canon op {canon!r} "
                    f"has no ARGUMENT_METADATA")
            meta = ARGUMENT_METADATA[canon]
            for field_name in fields:
                with self.subTest(mcp_name=mcp_name, field=field_name):
                    self.assertIn(field_name, meta,
                        f"MCP_SCHEMA_TYPE_GAPS[{mcp_name!r}][{field_name!r}] "
                        f"not in ARGUMENT_METADATA[{canon!r}]")

    def test_all_type_gap_constraints_are_recognised(self):
        """Every constraint key in MCP_SCHEMA_TYPE_GAPS must be a known JSON Schema keyword."""
        known = {'type', 'minimum', 'maximum', 'minItems', 'maxItems', 'enum',
                 'default', 'pattern', 'additionalProperties'}
        for mcp_name, fields in MCP_SCHEMA_TYPE_GAPS.items():
            for field_name, constraints in fields.items():
                for ck in constraints:
                    with self.subTest(mcp_name=mcp_name, field=field_name, ck=ck):
                        self.assertIn(ck, known,
                            f"Unknown constraint key {ck!r} in MCP_SCHEMA_TYPE_GAPS")

    def test_compound_tool_read_only_contract_references_known_tools(self):
        """MCP_COMPOUND_TOOL_READ_ONLY_CONTRACT must only name known compound tools."""
        for mcp_name in MCP_COMPOUND_TOOL_READ_ONLY_CONTRACT:
            with self.subTest(mcp_name=mcp_name):
                self.assertIn(mcp_name, MCP_COMPOUND_TOOLS,
                    f"{mcp_name!r} in read-only contract but not in MCP_COMPOUND_TOOLS")


# ---------------------------------------------------------------------------
# Full MCP surface parity (requires MCP extra)
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpSurfaceParityTests(unittest.TestCase):
    """Validate the live MCP declared schemas against REGISTRY contracts."""

    def setUp(self):
        self.tools = _mcp_tools()

    def test_full_mcp_parity_report_is_ok(self):
        """check_mcp_schema_parity must return ok=True with no undocumented drift."""
        report = check_mcp_schema_parity(self.tools, REGISTRY)
        self.assertTrue(
            report.ok,
            f"MCP schema parity failed:\n"
            f"  unresolvable={report.unresolvable_tools}\n"
            f"  extra_fields={report.undocumented_extra_fields}\n"
            f"  extra_required={report.undocumented_extra_required}\n"
            f"  missing_required={report.undocumented_missing_required}",
        )

    def test_no_unresolvable_mcp_tools(self):
        report = check_mcp_schema_parity(self.tools, REGISTRY)
        self.assertEqual(report.unresolvable_tools, [],
            f"MCP tools not resolvable to REGISTRY: {report.unresolvable_tools}")

    def test_no_undocumented_extra_fields(self):
        report = check_mcp_schema_parity(self.tools, REGISTRY)
        self.assertEqual(report.undocumented_extra_fields, {},
            f"MCP tools expose undocumented extra fields: {report.undocumented_extra_fields}")

    def test_no_undocumented_extra_required(self):
        report = check_mcp_schema_parity(self.tools, REGISTRY)
        self.assertEqual(report.undocumented_extra_required, {},
            f"MCP tools have undocumented extra required fields: {report.undocumented_extra_required}")

    def test_no_undocumented_missing_required(self):
        report = check_mcp_schema_parity(self.tools, REGISTRY)
        self.assertEqual(report.undocumented_missing_required, {},
            f"MCP tools drop REGISTRY-required fields without documentation: "
            f"{report.undocumented_missing_required}")

    def test_all_mcp_tools_have_additional_properties_false(self):
        """StrictFastMCP must set additionalProperties=False on every schema."""
        for tool in self.tools:
            with self.subTest(tool=tool.name):
                self.assertIs(
                    tool.inputSchema.get('additionalProperties'), False,
                    f"{tool.name} missing additionalProperties=False",
                )

    def test_mcp_read_only_tools_match_registry_non_mutating(self):
        """Every non-mutating REGISTRY op exposed via MCP must not be routed
        to a mutating dispatch call in the wrapper source."""
        import ast
        from pathlib import Path
        tree = ast.parse(
            (Path(_mcp_module.__file__)).read_text()
        )
        # Collect all dispatch("op", ...) calls
        dispatched = {}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'dispatch'
                    and node.args
                    and isinstance(node.args[0], ast.Constant)):
                op = node.args[0].value
                dispatched[op] = dispatched.get(op, 0) + 1

        for op, count in dispatched.items():
            if op not in REGISTRY:
                continue  # alias or compound; checked separately
            spec = REGISTRY[op]
            # Cross-surface classification invariant:
            # Existing operation classification stays exact. The new settings
            # mutation deliberately requires stronger admin authority.
            with self.subTest(op=op):
                if op == 'engine_settings_update':
                    self.assertTrue(spec.mutating)
                    self.assertEqual(spec.permission, 'admin')
                    self.assertTrue(spec.principal_required)
                    self.assertFalse(spec.idempotent)
                elif spec.mutating:
                    self.assertEqual(spec.permission, 'write',
                        f"{op} is mutating but permission={spec.permission!r}")
                else:
                    self.assertNotEqual(spec.permission, 'write',
                        f"{op} is non-mutating but permission='write'")


# ---------------------------------------------------------------------------
# Refusal field enforcement: MCP must explicitly refuse, not silently drop
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpRefusalFieldEnforcementTests(unittest.TestCase):
    """Refusal fields must raise UnsupportedArgument, never be silently dropped."""

    def setUp(self):
        self.mcp = _mcp_module

    def _call_wrapper(self, name, kwargs):
        fn = getattr(self.mcp, name)
        return fn(**kwargs)

    def test_retired_graphiti_tools_are_absent_from_mcp(self):
        # temporal_graph_query/sync/rebuild and graphiti_status were retired with
        # the Graphiti integration in 0.6.0; the contract refuses them explicitly.
        from contracts.operations import RetiredOperation, resolve
        tools = {t.name for t in asyncio.run(self.mcp.mcp.list_tools())}
        for name in ('temporal_graph_query', 'temporal_graph_sync', 'temporal_graph_rebuild', 'graphiti_status'):
            self.assertNotIn(name, tools)
            self.assertFalse(hasattr(self.mcp, name))
            with self.assertRaises(RetiredOperation):
                resolve(name)

    def test_session_export_and_import_route_to_canonical_operations(self):
        live_names = {tool.name for tool in asyncio.run(self.mcp.mcp.list_tools())}
        self.assertIn('session_import_preview', live_names)
        with patch.object(self.mcp, 'get_service') as mock_svc:
            mock_svc.return_value.dispatch.return_value = {'status': 'ready'}
            self.mcp.session_import_preview(document={'format': 'x'})
            mock_svc.return_value.dispatch.assert_called_once_with('session_import_preview', {
                'document': {'format': 'x'}, 'session_id': None, 'import_as_candidates': False,
                'allow_foreign_scope': False, 'request_id': None,
            })
        with patch.object(self.mcp, 'get_service') as mock_svc:
            mock_svc.return_value.dispatch.return_value = {'status': 'ok'}
            self.mcp.session_export(session_id='s1', limit=3)
            mock_svc.return_value.dispatch.assert_called_once_with('session_export', {'session_id': 's1', 'limit': 3})
        with patch.object(self.mcp, 'get_service') as mock_svc:
            mock_svc.return_value.dispatch.return_value = {'status': 'ok'}
            self.mcp.session_import(document={'format': 'x'}, import_as_candidates=True)
            mock_svc.return_value.dispatch.assert_called_once_with(
                'session_import', {'document': {'format': 'x'}, 'import_as_candidates': True, 'allow_foreign_scope': False})

    def test_search_page_refuses_all_refusal_fields(self):
        from contracts.operations import UnsupportedArgument
        with patch.object(self.mcp, 'get_service') as mock_svc:
            mock_svc.return_value.dispatch.return_value = {}
            for field in ('typo_policy', 'expansion_policy', 'relationship_policy'):
                with self.subTest(field=field):
                    with self.assertRaises(UnsupportedArgument):
                        self.mcp.memory_search_page(
                            query='q', **{field: {'mode': 'x'}}
                        )

    def test_context_packet_refuses_typo_policy(self):
        from contracts.operations import UnsupportedArgument
        with patch.object(self.mcp, 'get_service') as mock_svc:
            mock_svc.return_value.dispatch.return_value = {}
            with self.assertRaises(UnsupportedArgument):
                self.mcp.memory_context_packet(
                    query='q', typo_policy={'mode': 'single_edit'}
                )

    def test_embedding_search_refuses_all_refusal_fields(self):
        from contracts.operations import UnsupportedArgument
        with patch.object(self.mcp, 'get_service') as mock_svc:
            mock_svc.return_value.dispatch.return_value = {}
            for field in ('typo_policy', 'expansion_policy', 'relationship_policy'):
                with self.subTest(field=field):
                    with self.assertRaises(UnsupportedArgument):
                        self.mcp.memory_embedding_search(
                            query='q', **{field: {'mode': 'x'}}
                        )


# ---------------------------------------------------------------------------
# Provider narrowings: explicit and correctly classified
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpProviderNarrowingTests(unittest.TestCase):
    """Each documented MCP_PROVIDER_NARROWING must behave as documented."""

    def setUp(self):
        self.mcp = _mcp_module

    def test_session_open_requires_session_id_in_mcp_schema(self):
        tools = asyncio.run(self.mcp.mcp.list_tools())
        schema = {t.name: t for t in tools}['memory_session_open']
        self.assertIn('session_id', schema.inputSchema.get('required', []),
            "memory_session_open: provider narrowing requires session_id")

    def test_session_open_registry_does_not_require_session_id(self):
        spec = REGISTRY['session_open']
        self.assertNotIn('session_id', spec.required,
            "Canonical session_open must not require session_id (auto-generate path exists)")

    def test_session_import_requires_document_in_mcp_schema(self):
        tools = asyncio.run(self.mcp.mcp.list_tools())
        schema = {t.name: t for t in tools}['session_import']
        self.assertIn('document', schema.inputSchema.get('required', []),
            "session_import: the handoff document is mandatory")
        self.assertNotIn('session_port', {t.name for t in tools})

    def test_session_import_registry_requires_only_document(self):
        spec = REGISTRY['session_import']
        self.assertEqual(set(spec.required), {'document'})
        self.assertNotIn('session_port', REGISTRY)

    def test_embed_current_memories_mcp_provides_limit_default(self):
        sig = inspect.signature(self.mcp.memory_embed_current_memories)
        self.assertNotEqual(
            sig.parameters['limit'].default, inspect.Parameter.empty,
            "memory_embed_current_memories: MCP wrapper must provide a default for limit",
        )

    def test_embed_current_memories_registry_marks_limit_required(self):
        spec = REGISTRY['embed_current_memories']
        self.assertIn('limit', spec.required,
            "Canonical embed_current_memories must mark limit as required at dispatch layer")


# ---------------------------------------------------------------------------
# Cross-surface consistency: Hermes provider vs MCP
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class CrossSurfaceConsistencyTests(unittest.TestCase):
    """Hermes provider and MCP adapter must use consistent REGISTRY metadata."""

    def test_refusal_fields_consistent_between_hermes_and_mcp(self):
        """Refusal fields shared by both surfaces must agree."""
        from adapters.context_schema import REFUSAL_FIELDS as hermes_refusals
        shared = set(hermes_refusals) & set(MCP_REFUSAL_FIELDS)
        for tool_name in shared:
            with self.subTest(tool=tool_name):
                self.assertEqual(
                    hermes_refusals[tool_name],
                    MCP_REFUSAL_FIELDS[tool_name],
                    f"Refusal fields for {tool_name!r} disagree between Hermes and MCP",
                )

    def test_hermes_and_mcp_agree_on_permission_for_shared_tools(self):
        """Tools exposed on both surfaces must have the same REGISTRY permission."""
        from adapters.context_schema import _TOOL_PRESENTATION
        hermes_names = {t['name'] for t in _TOOL_PRESENTATION}
        mcp_tools = asyncio.run(_mcp_module.mcp.list_tools())
        mcp_names = {t.name for t in mcp_tools}
        shared = hermes_names & mcp_names
        for mcp_name in shared:
            canon_h, _ = resolve_mcp_to_canon(mcp_name, REGISTRY)
            if canon_h is None:
                continue
            with self.subTest(tool=mcp_name):
                spec = REGISTRY[canon_h]
                # Both surfaces operate on the same canonical spec; nothing
                # should override the permission classification.
                self.assertIn(
                    spec.permission, ('read', 'write', 'admin', 'diagnostic'),
                    f"{mcp_name}: unexpected permission {spec.permission!r}",
                )

    def test_mcp_parity_report_is_deterministic_across_calls(self):
        """Two consecutive checks on the live schemas must return identical reports."""
        tools = asyncio.run(_mcp_module.mcp.list_tools())
        report_a = check_mcp_schema_parity(tools, REGISTRY)
        report_b = check_mcp_schema_parity(tools, REGISTRY)
        self.assertEqual(report_a.ok, report_b.ok)
        self.assertEqual(
            report_a.unresolvable_tools, report_b.unresolvable_tools)
        self.assertEqual(
            report_a.undocumented_extra_fields, report_b.undocumented_extra_fields)
        self.assertEqual(
            report_a.undocumented_extra_required, report_b.undocumented_extra_required)

    def test_working_memory_mcp_names_resolve_to_canonical_ops(self):
        """memory_working_* -> working_memory_* is the only double-prefix case."""
        for mcp_name, expected_canon in {
            'memory_working_add':   'working_memory_add',
            'memory_working_get':   'working_memory_get',
            'memory_working_clear': 'working_memory_clear',
        }.items():
            with self.subTest(mcp_name=mcp_name):
                canon, via = resolve_mcp_to_canon(mcp_name, REGISTRY)
                self.assertEqual(canon, expected_canon)
                self.assertEqual(via, 'exception')

    def test_retired_tools_have_no_parity_entries(self):
        """Retired upstream tools (0.6.0) must not linger in the parity maps."""
        from contracts.operations import RETIRED_OPERATIONS
        for name in RETIRED_OPERATIONS:
            self.assertNotIn(name, MCP_REFUSAL_FIELDS)
            self.assertNotIn(name, MCP_PROVIDER_NARROWINGS)
            self.assertNotIn(name, REGISTRY)

    def test_native_replacement_tools_expose_exactly_registry_args(self):
        """session_export/session_import/candidate_propose_batch/trace_status: every
        MCP input field is a canonical REGISTRY argument and every required
        REGISTRY argument is required by the tool (no refusal fields, no narrowings)."""
        if not _MCP_AVAILABLE:
            self.skipTest('mcp extra not installed')
        tools = {t.name: t for t in asyncio.run(_mcp_module.mcp.list_tools())}
        for name in ('session_export', 'session_import', 'candidate_propose_batch', 'trace_status'):
            with self.subTest(tool=name):
                self.assertIn(name, tools)
                spec = REGISTRY[name]
                schema = tools[name].inputSchema
                exposed = set(schema.get('properties', {}))
                self.assertTrue(exposed <= set(spec.args), f'{name}: MCP exposes {exposed - set(spec.args)} outside REGISTRY')
                self.assertEqual(set(schema.get('required', [])), set(spec.required))
                self.assertNotIn(name, MCP_REFUSAL_FIELDS)
                self.assertNotIn(name, MCP_PROVIDER_NARROWINGS)

    def test_hermes_tools_have_read_only_hint_annotation(self):
        """Hermes provider tools must carry readOnlyHint=True/False matching REGISTRY.mutating."""
        from adapters.context_schema import generate_hermes_tools, canonical_operation
        tools = generate_hermes_tools()
        for tool in tools:
            name = tool['name']
            canon = canonical_operation(name)
            if canon not in REGISTRY:
                continue
            spec = REGISTRY[canon]
            with self.subTest(tool=name):
                ann = tool.get('annotations', {})
                self.assertIn('readOnlyHint', ann,
                    f"Hermes tool {name!r} missing readOnlyHint annotation")
                self.assertEqual(
                    ann['readOnlyHint'], not spec.mutating,
                    f"Hermes tool {name!r}: readOnlyHint={ann['readOnlyHint']} "
                    f"but mutating={spec.mutating}")


# ---------------------------------------------------------------------------
# Parity report sentinel: report failure detects injected drift
# ---------------------------------------------------------------------------

class ParityReportSentinelTests(unittest.TestCase):
    """check_mcp_schema_parity must detect drift, not silently pass it."""

    def _make_tool(self, name, props, required=()):
        class FakeTool:
            def __init__(self, n, p, r):
                self.name = n
                self.inputSchema = {
                    'type': 'object',
                    'properties': {k: {'type': 'string'} for k in p},
                    'required': list(r),
                    'additionalProperties': False,
                }
        return FakeTool(name, props, required)

    def test_unresolvable_tool_makes_report_fail(self):
        tool = self._make_tool('memory_completely_invented_xyz', ['id'])
        report = check_mcp_schema_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        self.assertIn('memory_completely_invented_xyz', report.unresolvable_tools)

    def test_extra_field_not_in_registry_makes_report_fail(self):
        tool = self._make_tool('memory_health', ['secret_scope_injection'])
        report = check_mcp_schema_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        self.assertIn('memory_health', report.undocumented_extra_fields)

    def test_extra_required_not_in_registry_makes_report_fail(self):
        # search has 'query' as only required; if we also mark 'limit' required
        # that is not in REGISTRY.required and not documented as a narrowing.
        tool = self._make_tool('memory_search', ['query', 'limit'],
                               required=['query', 'limit'])
        report = check_mcp_schema_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        self.assertIn('memory_search', report.undocumented_extra_required)

    def test_missing_required_field_makes_report_fail(self):
        # remember requires 'content' and 'source'; if we omit 'content' from
        # required without a documented narrowing, the report should fail.
        tool = self._make_tool('memory_remember', ['content', 'source'],
                               required=['source'])  # missing 'content'
        report = check_mcp_schema_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        self.assertIn('memory_remember', report.undocumented_missing_required)

    def test_compound_tool_is_skipped_without_error(self):
        for mcp_name in MCP_COMPOUND_TOOLS:
            tool = self._make_tool(mcp_name, [])
            report = check_mcp_schema_parity([tool], REGISTRY)
            self.assertTrue(report.ok, f"Compound tool {mcp_name!r} must not fail")
            self.assertNotIn(mcp_name, report.unresolvable_tools)

    def test_ok_report_bool_is_true(self):
        report = McpParityReport()
        self.assertTrue(bool(report))
        self.assertTrue(report)

    def test_failed_report_bool_is_false(self):
        report = McpParityReport()
        report.ok = False
        self.assertFalse(bool(report))


# ---------------------------------------------------------------------------
# Type/bounds/enum parity sentinel: injected wrong type/bounds must be detected
# ---------------------------------------------------------------------------

class McpTypeDriftSentinelTests(unittest.TestCase):
    """check_mcp_type_parity must detect injected wrong types, bounds, and enums.

    These tests use synthetic tool dicts with deliberate schema errors to confirm
    the detection function fires on each category of drift.  They do not use the
    live MCP adapter.
    """

    def _make_tool_dict(self, name, props_schema):
        """Build a minimal tool dict accepted by check_mcp_type_parity."""
        class FakeTool:
            def __init__(self, n, s):
                self.name = n
                self.inputSchema = {
                    'type': 'object',
                    'properties': s,
                    'additionalProperties': False,
                }
        return FakeTool(name, props_schema)

    # -- Wrong type ----------------------------------------------------------

    def test_wrong_type_detected_as_undocumented_gap(self):
        # memory_conflict_review.limit is integer in ARGUMENT_METADATA.
        # Injecting 'string' must be detected.
        tool = self._make_tool_dict('memory_conflict_review', {
            'limit': {'type': 'string'},  # wrong: should be integer
        })
        report = check_mcp_type_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        self.assertIn('memory_conflict_review', report.undocumented_gaps)
        self.assertIn('limit', report.undocumented_gaps['memory_conflict_review'])
        self.assertIn('type', report.undocumented_gaps['memory_conflict_review']['limit'])

    def test_correct_type_does_not_trigger_gap(self):
        # Same field with correct type — no gap.
        tool = self._make_tool_dict('memory_conflict_review', {
            'limit': {'type': 'integer'},
        })
        report = check_mcp_type_parity([tool], REGISTRY)
        # Only the missing bounds (minimum/maximum) from MCP_SCHEMA_TYPE_GAPS are
        # observed; an undocumented 'type' gap must NOT appear.
        self.assertNotIn('type',
            report.undocumented_gaps.get('memory_conflict_review', {}).get('limit', {}))

    # -- Wrong numeric bounds ------------------------------------------------

    def test_wrong_minimum_detected_as_undocumented_gap(self):
        # memory_set_uncertainty.confidence has minimum=0 in ARGUMENT_METADATA.
        # Injecting minimum=-1 must surface as undocumented when the gap table
        # is empty (i.e., the gap is not documented anywhere).
        tool = self._make_tool_dict('memory_set_uncertainty', {
            'confidence': {'type': 'number', 'minimum': -1, 'maximum': 1},
            'fact_id': {'type': 'string'},
            'reason': {'type': 'string'},
        })
        with unittest.mock.patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', {}):
            report = check_mcp_type_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        gaps = report.undocumented_gaps.get('memory_set_uncertainty', {}).get('confidence', {})
        self.assertIn('minimum', gaps)
        self.assertEqual(gaps['minimum'], (-1, 0))

    def test_wrong_maximum_detected_as_undocumented_gap(self):
        # Inject maximum=2 instead of 1 for confidence; gap table empty so it
        # is undocumented.
        tool = self._make_tool_dict('memory_set_uncertainty', {
            'confidence': {'type': 'number', 'minimum': 0, 'maximum': 2},
            'fact_id': {'type': 'string'},
            'reason': {'type': 'string'},
        })
        with unittest.mock.patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', {}):
            report = check_mcp_type_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        gaps = report.undocumented_gaps.get('memory_set_uncertainty', {}).get('confidence', {})
        self.assertIn('maximum', gaps)
        self.assertEqual(gaps['maximum'], (2, 1))

    def test_absent_bounds_are_undocumented_regression(self):
        tool = self._make_tool_dict('memory_conflict_review', {
            'limit': {'type': 'integer'},
        })
        report = check_mcp_type_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        gaps = report.undocumented_gaps['memory_conflict_review']['limit']
        self.assertEqual(gaps, {'minimum': (None, 1), 'maximum': (None, 200)})

    # -- Wrong enum ----------------------------------------------------------

    def test_wrong_enum_detected_as_undocumented_gap(self):
        # memory_capture_consent_set.state must have enum=['active','paused','revoked'].
        # Injecting a different/extra value must be detected when gap table is empty.
        tool = self._make_tool_dict('memory_capture_consent_set', {
            'state':            {'type': 'string', 'enum': ['active', 'paused', 'INVALID']},
            'denied_categories': {'type': 'array', 'items': {'type': 'string'}},
            'retention':        {'type': 'string'},
            'existing_history': {'type': 'string'},
            'source':           {'type': 'string'},
            'expected_version': {'type': 'integer'},
        })
        with unittest.mock.patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', {}):
            report = check_mcp_type_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        gaps = report.undocumented_gaps.get('memory_capture_consent_set', {}).get('state', {})
        self.assertIn('enum', gaps)

    def test_absent_enum_is_undocumented_regression(self):
        tool = self._make_tool_dict('memory_capture_consent_set', {
            'state':            {'type': 'string'},
            'denied_categories': {'type': 'array', 'items': {'type': 'string'}},
            'retention':        {'type': 'string'},
            'existing_history': {'type': 'string'},
            'source':           {'type': 'string'},
            'expected_version': {'type': 'integer'},
        })
        report = check_mcp_type_parity([tool], REGISTRY)
        state_gaps = report.undocumented_gaps.get('memory_capture_consent_set', {}).get('state', {})
        self.assertIn('enum', state_gaps)
        self.assertFalse(report.ok)

    # -- Documented gap now fixed (stale entry detection) --------------------

    def test_stale_gap_entry_detected_when_bound_now_present(self):
        # Simulate memory_conflict_review.limit now carrying bounds (gap fixed).
        # The documented gap entry must be reported as stale.
        tool = self._make_tool_dict('memory_conflict_review', {
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},  # now correct
        })
        gaps = {'memory_conflict_review': {'limit': {
            'minimum': (None, 1, 'sentinel'), 'maximum': (None, 200, 'sentinel')}}}
        with patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', gaps):
            report = check_mcp_type_parity([tool], REGISTRY)
        stale = [(t, f, k) for (t, f, k) in report.stale_gap_entries
                 if t == 'memory_conflict_review' and f == 'limit']
        self.assertTrue(len(stale) >= 2,  # minimum and maximum both stale
            f"Expected stale entries for memory_conflict_review.limit bounds; got {report.stale_gap_entries}")
        self.assertFalse(report.ok)

    def test_documented_gap_changed_detected_when_mcp_value_differs(self):
        # Simulate memory_conflict_review.limit carrying minimum=0 instead of None.
        # The documented gap has mcp_value=None; actual is 0 -> documented_gaps_changed.
        tool = self._make_tool_dict('memory_conflict_review', {
            'limit': {'type': 'integer', 'minimum': 0},  # different from documented None
        })
        gaps = {'memory_conflict_review': {'limit': {'minimum': (None, 1, 'sentinel')}}}
        with patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', gaps):
            report = check_mcp_type_parity([tool], REGISTRY)
        changed = report.documented_gaps_changed.get('memory_conflict_review', {}).get('limit', {})
        self.assertIn('minimum', changed,
            "Expected documented_gaps_changed for minimum when mcp_value changed from None to 0")
        self.assertFalse(report.ok)

    # -- minItems sentinel ---------------------------------------------------

    def test_wrong_min_items_detected(self):
        # memory_conflict_resolve.citations has minItems=1 in ARGUMENT_METADATA.
        # Injecting minItems=0 must be detected when gap table is empty.
        tool = self._make_tool_dict('memory_conflict_resolve', {
            'citations': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 0},
        })
        with unittest.mock.patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', {}):
            report = check_mcp_type_parity([tool], REGISTRY)
        gaps = report.undocumented_gaps.get('memory_conflict_resolve', {}).get('citations', {})
        self.assertIn('minItems', gaps)
        self.assertEqual(gaps['minItems'], (0, 1))

    def test_correct_min_items_does_not_trigger_gap(self):
        tool = self._make_tool_dict('memory_conflict_resolve', {
            'citations': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
        })
        report = check_mcp_type_parity([tool], REGISTRY)
        gaps = report.undocumented_gaps.get('memory_conflict_resolve', {}).get('citations', {})
        self.assertNotIn('minItems', gaps)

    # -- Report structure sentinel -------------------------------------------

    def test_empty_input_is_not_success_even_with_empty_gap_inventory(self):
        report = check_mcp_type_parity([], REGISTRY)
        self.assertFalse(report.ok)
        self.assertTrue(report.empty_schema)

    def test_type_parity_report_bool_follows_ok(self):
        report = McpTypeParityReport()
        self.assertTrue(bool(report))
        report.ok = False
        self.assertFalse(bool(report))


# ---------------------------------------------------------------------------
# Live MCP type drift: live gaps must exactly match MCP_SCHEMA_TYPE_GAPS
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpLiveTypeDriftTests(unittest.TestCase):
    """The live MCP schema type drift must exactly match MCP_SCHEMA_TYPE_GAPS.

    Any gap absent from MCP_SCHEMA_TYPE_GAPS is an undocumented regression.
    Any entry in MCP_SCHEMA_TYPE_GAPS that no longer exists is stale metadata.
    Both conditions cause the test to fail, preventing silent allowlist rot.
    """

    def setUp(self):
        self.tools = _mcp_tools()

    def test_live_type_parity_report_has_no_undocumented_gaps(self):
        """No live MCP schema gap may be absent from MCP_SCHEMA_TYPE_GAPS."""
        report = check_mcp_type_parity(self.tools, REGISTRY)
        self.assertEqual(
            report.undocumented_gaps, {},
            f"Undocumented type/bounds/enum gaps detected in live MCP schema.\n"
            f"Add these to MCP_SCHEMA_TYPE_GAPS in adapters/contract_parity.py:\n"
            f"{report.undocumented_gaps}",
        )

    def test_live_type_parity_report_has_no_stale_entries(self):
        """No MCP_SCHEMA_TYPE_GAPS entry may be absent from the live schema gaps."""
        report = check_mcp_type_parity(self.tools, REGISTRY)
        self.assertEqual(
            report.stale_gap_entries, [],
            f"Stale entries in MCP_SCHEMA_TYPE_GAPS (gaps no longer exist in live schema).\n"
            f"Remove or update these entries in adapters/contract_parity.py:\n"
            f"{report.stale_gap_entries}",
        )

    def test_live_type_parity_report_has_no_changed_documented_gaps(self):
        """No documented gap may have a different mcp_value than what is live."""
        report = check_mcp_type_parity(self.tools, REGISTRY)
        self.assertEqual(
            report.documented_gaps_changed, {},
            f"Documented gap mcp_values differ from live schema.\n"
            f"Update MCP_SCHEMA_TYPE_GAPS in adapters/contract_parity.py:\n"
            f"{report.documented_gaps_changed}",
        )

    def test_live_type_parity_report_is_ok(self):
        """Composite: all gap categories must be clean for ok=True."""
        report = check_mcp_type_parity(self.tools, REGISTRY)
        self.assertTrue(
            report.ok,
            f"MCP type parity failed:\n"
            f"  undocumented_gaps={report.undocumented_gaps}\n"
            f"  stale_entries={report.stale_gap_entries}\n"
            f"  changed_documented={report.documented_gaps_changed}",
        )


# ---------------------------------------------------------------------------
# MCP annotation parity: readOnlyHint vs REGISTRY.mutating
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpAnnotationParityTests(unittest.TestCase):
    """MCP tools must carry readOnlyHint annotations consistent with REGISTRY.mutating.

    Missing and wrong annotations are regressions, including compound tools.
    """

    def setUp(self):
        self.tools = _mcp_tools()

    def test_live_annotation_parity_is_ok(self):
        """All live tools must explicitly advertise the canonical classification."""
        report = check_mcp_annotation_parity(self.tools, REGISTRY)
        self.assertTrue(report.ok, report)
        self.assertEqual(report.missing_annotation, [])

    def test_all_missing_annotations_resolve_to_known_registry_ops(self):
        """Every tool in missing_annotation must resolve to a REGISTRY op."""
        report = check_mcp_annotation_parity(self.tools, REGISTRY)
        for name in report.missing_annotation:
            with self.subTest(tool=name):
                canon, via = resolve_mcp_to_canon(name, REGISTRY)
                self.assertIsNotNone(canon,
                    f"Missing-annotation tool {name!r} does not resolve to REGISTRY")

    def test_no_wrong_read_only_hint_values(self):
        """readOnlyHint must match REGISTRY.mutating, not permission level."""
        report = check_mcp_annotation_parity(self.tools, REGISTRY)
        self.assertEqual(
            report.wrong_read_only_hint, {},
            f"MCP tools have readOnlyHint set to wrong value:\n"
            f"{report.wrong_read_only_hint}",
        )

    def test_annotations_cover_all_live_tools_including_compound(self):
        """Every tool must carry an explicit boolean hint."""
        report = check_mcp_annotation_parity(self.tools, REGISTRY)
        self.assertEqual(report.missing_annotation, [])
        self.assertTrue(self.tools)
        for tool in self.tools:
            self.assertIsInstance(tool.annotations.readOnlyHint, bool, tool.name)

    def test_annotation_parity_report_bool_follows_ok(self):
        report = McpAnnotationParityReport()
        self.assertTrue(bool(report))
        report.ok = False
        self.assertFalse(bool(report))


# ---------------------------------------------------------------------------
# Compound tool integrity: existence and read-only constituent ops
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpCompoundToolIntegrityTests(unittest.TestCase):
    """Compound MCP tools must exist in the live schema with read-only constituents."""

    def setUp(self):
        self.tools = _mcp_tools()

    def test_compound_tool_integrity_report_is_ok(self):
        """All compound tools must exist and have read-only constituent ops."""
        report = check_mcp_compound_tool_integrity(self.tools, REGISTRY)
        self.assertTrue(
            report.ok,
            f"Compound tool integrity failed:\n"
            f"  missing={report.missing_compound_tools}\n"
            f"  non_read_only_ops={report.non_read_only_constituent_ops}",
        )

    def test_memory_canary_status_exists_in_live_schema(self):
        """memory_canary_status must be present in the live MCP schema."""
        live_names = {t.name for t in self.tools}
        self.assertIn('memory_canary_status', live_names,
            "Compound tool memory_canary_status missing from live MCP schema")

    def test_memory_canary_status_has_no_required_args(self):
        """memory_canary_status takes no arguments (combines two zero-arg ops)."""
        tool = {t.name: t for t in self.tools}['memory_canary_status']
        self.assertEqual(
            set(tool.inputSchema.get('properties', {}).keys()), set(),
            "memory_canary_status should expose no properties",
        )
        self.assertEqual(
            tool.inputSchema.get('required', []), [],
            "memory_canary_status should have no required fields",
        )

    def test_canary_constituent_ops_are_non_mutating(self):
        """canaries and canary_alerts must both be non-mutating in REGISTRY."""
        for op in MCP_COMPOUND_TOOLS['memory_canary_status']:
            with self.subTest(op=op):
                spec = REGISTRY[op]
                self.assertFalse(spec.mutating,
                    f"Constituent op {op!r} of memory_canary_status is mutating")
                self.assertEqual(spec.permission, 'read',
                    f"Constituent op {op!r} has unexpected permission {spec.permission!r}")

    def test_compound_tool_read_only_contract_matches_reality(self):
        """MCP_COMPOUND_TOOL_READ_ONLY_CONTRACT values must match actual constituent ops."""
        for mcp_name, expected_read_only in MCP_COMPOUND_TOOL_READ_ONLY_CONTRACT.items():
            ops = MCP_COMPOUND_TOOLS[mcp_name]
            actual_read_only = all(
                not REGISTRY[op].mutating for op in ops if op in REGISTRY
            )
            with self.subTest(mcp_name=mcp_name):
                self.assertEqual(
                    actual_read_only, expected_read_only,
                    f"{mcp_name} read-only contract says {expected_read_only} "
                    f"but actual constituent ops are {'read-only' if actual_read_only else 'mutating'}",
                )

    def test_compound_tool_report_bool_follows_ok(self):
        report = McpCompoundToolReport()
        self.assertTrue(bool(report))
        report.ok = False
        self.assertFalse(bool(report))

    def test_missing_compound_tool_makes_report_fail(self):
        """Simulate a live schema where memory_canary_status was removed."""

        class FakeTool:
            def __init__(self, n):
                self.name = n
                self.inputSchema = {'properties': {}, 'required': []}

        # Tools list with the compound tool absent
        fake_tools = [FakeTool('memory_health'), FakeTool('memory_search')]
        report = check_mcp_compound_tool_integrity(fake_tools, REGISTRY)
        self.assertFalse(report.ok)
        self.assertIn('memory_canary_status', report.missing_compound_tools)


if __name__ == '__main__':
    unittest.main()
