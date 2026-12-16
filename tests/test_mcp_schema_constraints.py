"""Issue 36: MCP schema metadata gaps fixed in adapters/palimpsest_mcp.py.

Proves:
  - All 125 MCP tools carry readOnlyHint matching REGISTRY.mutating (annotation gap closed).
  - No wrong readOnlyHint values (annotation set but wrong).
  - 41 type/bounds/enum constraints previously absent from FastMCP schema are now present.
  - No undocumented type/bounds/enum gaps remain in the live MCP schema.
  - Negative sentinels confirm detection fires when constraints are absent.
  - check_mcp_schema_parity remains ok (no field/required drift introduced).
  - check_mcp_compound_tool_integrity remains ok.
  - The resolved gap inventory is empty; negative sentinels still detect drift.

Isolated: no network, no model APIs, no production DB.
Run with:
    PYTHONPATH=$PWD \\
        .venv/bin/python \\
        -m unittest tests.test_mcp_schema_constraints
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import unittest.mock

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
    McpTypeParityReport,
    MCP_COMPOUND_TOOLS,
    MCP_SCHEMA_TYPE_GAPS,
    check_mcp_annotation_parity,
    check_mcp_compound_tool_integrity,
    check_mcp_schema_parity,
    check_mcp_type_parity,
    resolve_mcp_to_canon,
)
from contracts.operations import ARGUMENT_METADATA, REGISTRY

# Keep the dedicated working-memory admission/drift sentinels on the existing
# dependency-required adapter CI selection, not only optional core discovery.
from tests.test_mcp_working_schema import WorkingMemoryMcpSchemaTests


def _mcp_tools():
    """Return MCP tool list synchronously."""
    return asyncio.run(_mcp_module.mcp.list_tools())


# ---------------------------------------------------------------------------
# readOnlyHint annotation parity: adapter now sets it on every tool
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpAnnotationFixedTests(unittest.TestCase):
    """After the issue-36 fix, every MCP tool carries readOnlyHint matching REGISTRY.mutating.

    This replaces the previous gap-documenting tests in McpAnnotationParityTests
    which asserted the absence of annotations.  We now assert their presence and
    correctness.
    """

    def setUp(self):
        self.tools = _mcp_tools()

    def test_annotation_parity_report_is_ok(self):
        """check_mcp_annotation_parity must return ok=True after the fix."""
        report = check_mcp_annotation_parity(self.tools, REGISTRY)
        self.assertTrue(
            report.ok,
            f"Expected annotation parity to be ok after adapter fix.\n"
            f"  missing_annotation={report.missing_annotation}\n"
            f"  wrong_read_only_hint={report.wrong_read_only_hint}",
        )

    def test_no_missing_read_only_hint(self):
        """No resolvable MCP tool may be missing readOnlyHint after the fix."""
        report = check_mcp_annotation_parity(self.tools, REGISTRY)
        self.assertEqual(
            report.missing_annotation, [],
            f"Tools missing readOnlyHint (all should be set after fix):\n"
            f"{report.missing_annotation}",
        )

    def test_no_wrong_read_only_hint(self):
        """No MCP tool may carry readOnlyHint set to the wrong value."""
        report = check_mcp_annotation_parity(self.tools, REGISTRY)
        self.assertEqual(
            report.wrong_read_only_hint, {},
            f"Tools with wrong readOnlyHint value:\n{report.wrong_read_only_hint}",
        )

    def test_read_only_tools_have_hint_true(self):
        """All non-mutating REGISTRY ops exposed via MCP must have readOnlyHint=True."""
        tool_map = {t.name: t for t in self.tools}
        errors = []
        for tool in self.tools:
            canon, via = resolve_mcp_to_canon(tool.name, REGISTRY)
            if via in ('compound', 'unresolvable') or canon is None:
                continue
            spec = REGISTRY[canon]
            if spec.mutating:
                continue
            hint = getattr(tool.annotations, 'readOnlyHint', None) if tool.annotations else None
            if hint is not True:
                errors.append(f"{tool.name}: expected readOnlyHint=True, got {hint!r}")
        self.assertEqual(errors, [], "\n".join(errors))

    def test_write_tools_have_hint_false(self):
        """All mutating REGISTRY ops exposed via MCP must have readOnlyHint=False."""
        errors = []
        for tool in self.tools:
            canon, via = resolve_mcp_to_canon(tool.name, REGISTRY)
            if via in ('compound', 'unresolvable') or canon is None:
                continue
            spec = REGISTRY[canon]
            if not spec.mutating:
                continue
            hint = getattr(tool.annotations, 'readOnlyHint', None) if tool.annotations else None
            if hint is not False:
                errors.append(f"{tool.name}: expected readOnlyHint=False, got {hint!r}")
        self.assertEqual(errors, [], "\n".join(errors))

    def test_explicit_source_tools_extend_the_prior_tool_inventory(self):
        """Keep prior tools while adding authorized source reads and proposals.

        0.6.0 retired four upstream-backed MCP tools (mem0_extract_candidates,
        session_port, temporal_graph_query, langfuse_status) and added five
        native ones (candidate_propose_batch, candidate_review_approve,
        session_export, session_import, trace_status); the remaining 122 must
        not silently disappear.
        """
        source_tools = {'memory_knowledge_status', 'memory_source_list',
                        'memory_source_inspect', 'memory_source_refresh_history', 'memory_source_documents',
                        'memory_source_document', 'memory_source_search',
                        'memory_source_memory_list', 'memory_source_graph',
                        'memory_source_memory_propose', 'memory_source_upload_preview'}
        additive_tools = source_tools | {
            'code_incoming_calls', 'code_outgoing_dependencies', 'code_symbol_search',
            'code_scope_preview', 'code_untracked_preview', 'code_untracked_index',
            'code_repository_unregister_preview', 'code_repository_unregister',
            'code_revision_snapshots', 'code_revision_compare',
            'code_architecture_preview', 'code_architecture_propose',
            'memory_native_tls_inspect', 'memory_representations',
            'session_import_preview', 'session_export_select', 'session_signature_verify',
            'memory_entity_identity_preview', 'memory_entity_identity_link',
            'memory_entity_identity_revoke',
            'memory_correction_batch',
            'memory_source_policy_preview', 'memory_source_policy_apply',
            'memory_bsc_put_association', 'memory_bsc_query_association',
            'memory_bsc_put_sequence', 'memory_bsc_query_sequence',
            'memory_bsc_invalidate_projection', 'memory_bsc_rebuild_projections',
            'memory_bsc_purge_expired', 'memory_bsc_recover_projections',
            'candidate_review_preview',
        }
        self.assertTrue(additive_tools <= {tool.name for tool in self.tools})
        self.assertEqual(len(self.tools) - len(additive_tools), 130)
        self.assertTrue({'memory_engine_settings_read', 'memory_engine_settings_update', 'code_project_overview', 'memory_brain_map', 'memory_bsc_rebuild', 'memory_bsc_association_recall', 'memory_bsc_sequence_recall'} <=
                        {tool.name for tool in self.tools})
        # test_mcp_generation pins every original schema unchanged.


# ---------------------------------------------------------------------------
# Type/bounds/enum: all 41 previously-documented gaps are now fixed
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpConstraintFixedTests(unittest.TestCase):
    """After the issue-36 fix, all 41 constraint gaps are closed in the adapter.

    Check the live schema, not merely whether an old allowlist became stale.
    """

    def setUp(self):
        self.tools = _mcp_tools()

    def test_no_undocumented_type_gaps(self):
        """No constraint gap may be present in the live schema that is not in MCP_SCHEMA_TYPE_GAPS."""
        report = check_mcp_type_parity(self.tools, REGISTRY)
        self.assertEqual(
            report.undocumented_gaps, {},
            f"Undocumented gaps found in live MCP schema after fix:\n"
            f"{report.undocumented_gaps}",
        )

    def test_no_documented_gaps_changed(self):
        """No MCP_SCHEMA_TYPE_GAPS entry may have a different mcp_value than recorded."""
        report = check_mcp_type_parity(self.tools, REGISTRY)
        self.assertEqual(
            report.documented_gaps_changed, {},
            f"Documented gap values differ from live schema:\n"
            f"{report.documented_gaps_changed}",
        )

    def test_live_type_parity_has_no_exemptions_or_stale_entries(self):
        self.assertEqual(MCP_SCHEMA_TYPE_GAPS, {})
        report = check_mcp_type_parity(self.tools, REGISTRY)
        self.assertTrue(report.ok, report)
        self.assertEqual(report.stale_gap_entries, [])

    def test_every_advertised_canonical_constraint_matches_directly(self):
        # Independently compare canonical values without the parity normalizer
        # or allowlist. Nullable fields retain a single constrained value branch.
        checked = 0
        for tool in self.tools:
            canon, _ = resolve_mcp_to_canon(tool.name, REGISTRY)
            metadata = ARGUMENT_METADATA.get(canon, {})
            props = tool.inputSchema.get('properties', {})
            for field in props.keys() & metadata.keys():
                prop = props[field]
                branches = [b for b in prop.get('anyOf', [prop]) if b.get('type') != 'null']
                self.assertEqual(len(branches), 1, (tool.name, field, prop))
                actual = branches[0]
                expected = metadata[field].to_schema()
                for key in ('type', 'minimum', 'maximum', 'minItems', 'maxItems', 'enum', 'default'):
                    if key not in expected:
                        continue
                    value = actual.get(key)
                    if key == 'enum':
                        value = actual.get('enum', [actual['const']] if 'const' in actual else None)
                        self.assertIsNotNone(value, (tool.name, field))
                        value = sorted(value)
                    wanted = sorted(expected[key]) if key == 'enum' else expected[key]
                    with self.subTest(tool=tool.name, field=field, constraint=key):
                        self.assertEqual(value, wanted)
                    checked += 1
        self.assertGreater(checked, 100, 'Do not accept an empty or partial schema check')

    def test_nullable_bounds_and_enum_branches_retain_null(self):
        tools = {t.name: t for t in self.tools}
        for name, field in (('memory_usefulness_feedback', 'usefulness'),
                            ('memory_usefulness_feedback', 'factuality')):
            prop = tools[name].inputSchema['properties'][field]
            self.assertIn({'type': 'null'}, prop['anyOf'])
            self.assertIsNone(prop['default'])
        from adapters.contract_parity import _extract_mcp_effective_schema
        nullable_enum = {'anyOf': [{'type': 'null'}, {'type': 'string', 'const': 'durable'}]}
        self.assertEqual(_extract_mcp_effective_schema(nullable_enum)['enum'], ['durable'])

    def test_diagnostics_fields_require_an_explicit_adapter_decision(self):
        # A registry-only diagnostics query extension must fail here, not be
        # silently skipped by the per-present-field type comparison.
        props = next(t for t in self.tools if t.name == 'memory_retrieval_diagnostics').inputSchema['properties']
        self.assertEqual(set(props), REGISTRY['retrieval_diagnostics'].args)

    def test_actual_generated_schemas_are_deterministic_across_hash_seeds(self):
        code = (
            'import asyncio,json; from adapters.palimpsest_mcp import mcp; '
            'print(json.dumps([t.model_dump(mode="json") for t in asyncio.run(mcp.list_tools())], '
            'sort_keys=True,separators=(",",":")))'
        )
        expected = json.dumps([t.model_dump(mode='json') for t in self.tools],
                              sort_keys=True, separators=(',', ':'))
        for seed in ('1', '2', '937'):
            result = subprocess.run([sys.executable, '-c', code],
                cwd=Path(__file__).resolve().parents[1],
                env=dict(os.environ, PYTHONHASHSEED=seed),
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), expected, seed)


# ---------------------------------------------------------------------------
# Specific constraint spot-checks: prove individual fields are now correct
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpConstraintSpotTests(unittest.TestCase):
    """Spot-check specific constrained fields that were previously absent."""

    def setUp(self):
        self.tools = _mcp_tools()
        self.tool_map = {t.name: t for t in self.tools}

    def _props(self, tool_name):
        tool = self.tool_map[tool_name]
        return tool.inputSchema.get('properties', {})

    def _eff(self, tool_name, field):
        from adapters.contract_parity import _extract_mcp_effective_schema
        return _extract_mcp_effective_schema(self._props(tool_name).get(field, {}))

    # -- Limit bounds (integer range) --

    def test_search_hybrid_limit_bounds(self):
        eff = self._eff('memory_search_hybrid', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 20)

    def test_search_page_limit_bounds(self):
        eff = self._eff('memory_search_page', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 100)

    def test_embedding_search_limit_bounds(self):
        eff = self._eff('memory_embedding_search', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 1000)

    def test_retrieval_attribution_limit_bounds(self):
        eff = self._eff('memory_retrieval_attribution', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 20)

    def test_conflict_review_limit_bounds(self):
        eff = self._eff('memory_conflict_review', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 200)

    def test_candidate_duplicate_groups_limit_bounds(self):
        eff = self._eff('memory_candidate_duplicate_groups', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 100)

    def test_candidate_duplicate_groups_scan_limit_bounds(self):
        eff = self._eff('memory_candidate_duplicate_groups', 'scan_limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 500)

    def test_context_packet_budget_minimum(self):
        eff = self._eff('memory_context_packet', 'budget')
        self.assertEqual(eff.get('minimum'), 1)

    def test_retrieval_diagnostics_scan_limit_bounds(self):
        eff = self._eff('memory_retrieval_diagnostics', 'scan_limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 1000)

    def test_capture_consent_history_limit_bounds(self):
        eff = self._eff('memory_capture_consent_history', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 500)

    def test_correction_history_limit_bounds(self):
        eff = self._eff('memory_correction_history', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 500)

    def test_conflict_history_limit_bounds(self):
        eff = self._eff('memory_conflict_history', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 500)

    def test_forget_cleanup_process_limit_bounds(self):
        eff = self._eff('memory_forget_cleanup_process', 'limit')
        self.assertEqual(eff.get('minimum'), 1)
        self.assertEqual(eff.get('maximum'), 1000)

    # -- Float unit-interval bounds --

    def test_set_uncertainty_confidence_bounds(self):
        eff = self._eff('memory_set_uncertainty', 'confidence')
        self.assertEqual(eff.get('minimum'), 0)
        self.assertEqual(eff.get('maximum'), 1)

    def test_usefulness_feedback_usefulness_bounds(self):
        eff = self._eff('memory_usefulness_feedback', 'usefulness')
        self.assertEqual(eff.get('minimum'), 0)
        self.assertEqual(eff.get('maximum'), 1)

    def test_usefulness_feedback_factuality_bounds(self):
        eff = self._eff('memory_usefulness_feedback', 'factuality')
        self.assertEqual(eff.get('minimum'), 0)
        self.assertEqual(eff.get('maximum'), 1)

    # -- Non-negative integer bounds --

    def test_doc_sync_expected_revision_nonnegative(self):
        eff = self._eff('memory_doc_sync', 'expected_revision')
        self.assertEqual(eff.get('minimum'), 0)

    def test_capture_consent_set_expected_version_nonnegative(self):
        eff = self._eff('memory_capture_consent_set', 'expected_version')
        self.assertEqual(eff.get('minimum'), 0)

    # -- Enum fields --

    def test_document_name_enum(self):
        eff = self._eff('memory_document', 'name')
        self.assertIn('enum', eff)
        self.assertEqual(sorted(eff['enum']), ['MEMORY.md', 'USER.md'])

    def test_doc_sync_name_enum(self):
        eff = self._eff('memory_doc_sync', 'name')
        self.assertIn('enum', eff)
        self.assertEqual(sorted(eff['enum']), ['MEMORY.md', 'USER.md'])

    def test_capture_consent_set_state_enum(self):
        eff = self._eff('memory_capture_consent_set', 'state')
        self.assertIn('enum', eff)
        self.assertEqual(sorted(eff['enum']), ['active', 'paused', 'revoked'])

    def test_capture_consent_set_retention_enum(self):
        eff = self._eff('memory_capture_consent_set', 'retention')
        self.assertIn('enum', eff)
        self.assertEqual(sorted(eff['enum']), ['durable', 'no_capture'])

    def test_capture_consent_set_existing_history_enum(self):
        eff = self._eff('memory_capture_consent_set', 'existing_history')
        self.assertIn('enum', eff)
        self.assertEqual(sorted(eff['enum']), ['retain', 'separate_erasure'])

    def test_retrieval_attribution_event_enum(self):
        eff = self._eff('memory_retrieval_attribution', 'event')
        self.assertIn('enum', eff)
        self.assertEqual(sorted(eff['enum']), ['cited', 'contradicted', 'supplied', 'used'])

    def test_ingest_turn_retention_enum(self):
        eff = self._eff('memory_ingest_turn', 'retention')
        # Either 'enum': ['durable'] or 'const': 'durable' is acceptable;
        # the constraint must express that only 'durable' is accepted.
        has_enum = eff.get('enum') == ['durable']
        has_const = eff.get('const') == 'durable'
        self.assertTrue(
            has_enum or has_const,
            f"memory_ingest_turn.retention must restrict to 'durable'; got {eff!r}",
        )

    # -- Array constraints --

    def test_conflict_resolve_citations_min_items(self):
        eff = self._eff('memory_conflict_resolve', 'citations')
        self.assertEqual(
            eff.get('minItems'), 1,
            f"memory_conflict_resolve.citations must have minItems=1; got {eff!r}",
        )


# ---------------------------------------------------------------------------
# Existing parity checks must still pass (no regressions)
# ---------------------------------------------------------------------------

@unittest.skipUnless(_MCP_AVAILABLE, "MCP extra not installed")
class McpRegressionTests(unittest.TestCase):
    """Verify that the adapter changes introduce no regressions in field/required parity."""

    def setUp(self):
        self.tools = _mcp_tools()

    def test_schema_parity_still_ok(self):
        """check_mcp_schema_parity must still be ok after adding annotations/constraints."""
        report = check_mcp_schema_parity(self.tools, REGISTRY)
        self.assertTrue(
            report.ok,
            f"Schema parity regressed after adapter change:\n"
            f"  extra_fields={report.undocumented_extra_fields}\n"
            f"  extra_required={report.undocumented_extra_required}\n"
            f"  missing_required={report.undocumented_missing_required}\n"
            f"  unresolvable={report.unresolvable_tools}",
        )

    def test_compound_tool_integrity_still_ok(self):
        """check_mcp_compound_tool_integrity must still be ok."""
        report = check_mcp_compound_tool_integrity(self.tools, REGISTRY)
        self.assertTrue(
            report.ok,
            f"Compound tool integrity regressed:\n"
            f"  missing={report.missing_compound_tools}\n"
            f"  non_read_only={report.non_read_only_constituent_ops}",
        )

    def test_additional_properties_false_on_all_tools(self):
        """StrictFastMCP must still set additionalProperties=False on every tool."""
        errors = []
        for tool in self.tools:
            if not tool.inputSchema.get('additionalProperties') is False:
                errors.append(f"{tool.name}: additionalProperties={tool.inputSchema.get('additionalProperties')!r}")
        self.assertEqual(errors, [], "\n".join(errors))

    def test_no_new_unresolvable_tools(self):
        """No new unresolvable tools may appear after adding constraints."""
        report = check_mcp_schema_parity(self.tools, REGISTRY)
        self.assertEqual(
            report.unresolvable_tools, [],
            f"Unresolvable tools found (regression): {report.unresolvable_tools}",
        )


# ---------------------------------------------------------------------------
# Negative sentinels: detection fires when annotations/constraints are absent
# ---------------------------------------------------------------------------

class NegativeAnnotationSentinelTests(unittest.TestCase):
    """When readOnlyHint is absent, check_mcp_annotation_parity must detect it."""

    def _make_tool(self, name, mutating=False, annotations=None):
        class FakeTool:
            def __init__(self, n, ann):
                self.name = n
                self.annotations = ann
                self.inputSchema = {'properties': {}, 'required': []}
        return FakeTool(name, annotations)

    def test_missing_annotation_detected_for_read_tool(self):
        """A read tool (non-mutating) with no annotations must appear in missing_annotation."""
        tool = self._make_tool('memory_health', annotations=None)
        report = check_mcp_annotation_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        self.assertIn('memory_health', report.missing_annotation)

    def test_wrong_read_only_hint_detected(self):
        """readOnlyHint=False on a read-only op must appear in wrong_read_only_hint."""
        tool = self._make_tool('memory_health', annotations={'readOnlyHint': False})
        report = check_mcp_annotation_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        self.assertIn('memory_health', report.wrong_read_only_hint)

    def test_correct_read_only_hint_passes(self):
        """readOnlyHint=True on a read-only op must not appear in any error list."""
        tool = self._make_tool('memory_health', annotations={'readOnlyHint': True})
        report = check_mcp_annotation_parity([tool], REGISTRY)
        self.assertTrue(report.ok)
        self.assertNotIn('memory_health', report.missing_annotation)
        self.assertNotIn('memory_health', report.wrong_read_only_hint)

    def test_wrong_annotation_on_write_tool_detected(self):
        """readOnlyHint=True on a mutating op must appear in wrong_read_only_hint."""
        tool = self._make_tool('memory_remember', annotations={'readOnlyHint': True})
        report = check_mcp_annotation_parity([tool], REGISTRY)
        self.assertFalse(report.ok)
        self.assertIn('memory_remember', report.wrong_read_only_hint)


class NegativeConstraintSentinelTests(unittest.TestCase):
    """When bounds/enums are absent in the live schema, drift tests must detect them."""

    def _make_tool(self, name, props):
        class FakeTool:
            def __init__(self, n, p):
                self.name = n
                self.inputSchema = {'properties': p, 'required': []}
                self.annotations = None
        return FakeTool(name, props)

    def test_absent_limit_bound_detected_when_gap_table_empty(self):
        """When limit has no minimum/maximum, it must be detected as undocumented gap."""
        tool = self._make_tool('memory_search_hybrid', {
            'query': {'type': 'string'},
            'limit': {'type': 'integer'},  # no bounds
        })
        with unittest.mock.patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', {}):
            report = check_mcp_type_parity([tool], REGISTRY)
        gaps = report.undocumented_gaps.get('memory_search_hybrid', {}).get('limit', {})
        self.assertIn('minimum', gaps)
        self.assertIn('maximum', gaps)
        self.assertFalse(report.ok)

    def test_absent_enum_detected_when_gap_table_empty(self):
        """When name has no enum, it must be detected as undocumented gap."""
        tool = self._make_tool('memory_document', {
            'name': {'type': 'string'},  # no enum
        })
        with unittest.mock.patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', {}):
            report = check_mcp_type_parity([tool], REGISTRY)
        gaps = report.undocumented_gaps.get('memory_document', {}).get('name', {})
        self.assertIn('enum', gaps)
        self.assertFalse(report.ok)

    def test_correct_bounds_not_flagged(self):
        """Correct limit bounds must not be flagged as a gap."""
        tool = self._make_tool('memory_search_hybrid', {
            'query': {'type': 'string'},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20},
        })
        report = check_mcp_type_parity([tool], REGISTRY)
        gaps = report.undocumented_gaps.get('memory_search_hybrid', {})
        self.assertNotIn('limit', gaps)

    def test_correct_enum_not_flagged(self):
        """Correct name enum must not be flagged as a gap."""
        tool = self._make_tool('memory_document', {
            'name': {'type': 'string', 'enum': ['MEMORY.md', 'USER.md']},
        })
        report = check_mcp_type_parity([tool], REGISTRY)
        gaps = report.undocumented_gaps.get('memory_document', {})
        self.assertNotIn('name', gaps)

    def test_wrong_maximum_detected(self):
        """A wrong maximum value must be detected as an undocumented gap."""
        tool = self._make_tool('memory_search_hybrid', {
            'query': {'type': 'string'},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 999},  # wrong max
        })
        with unittest.mock.patch('adapters.contract_parity.MCP_SCHEMA_TYPE_GAPS', {}):
            report = check_mcp_type_parity([tool], REGISTRY)
        gaps = report.undocumented_gaps.get('memory_search_hybrid', {}).get('limit', {})
        self.assertIn('maximum', gaps)
        self.assertEqual(gaps['maximum'], (999, 20))


# ---------------------------------------------------------------------------
# Gap-table clearance: resolved entries must not remain as exemptions
# ---------------------------------------------------------------------------

class GapTableClearanceTests(unittest.TestCase):
    def test_no_resolved_constraint_remains_exempt(self):
        self.assertEqual(MCP_SCHEMA_TYPE_GAPS, {})

    def test_compound_annotations_are_checked(self):
        for annotations in (None, {}, {'readOnlyHint': False}):
            tool = {'name': 'memory_canary_status', 'annotations': annotations}
            report = check_mcp_annotation_parity([tool], REGISTRY)
            self.assertFalse(report.ok, annotations)
        report = check_mcp_annotation_parity([
            {'name': 'memory_canary_status', 'annotations': {'readOnlyHint': True}}], REGISTRY)
        self.assertTrue(report.ok, report)

    def test_nullable_bounds_and_enums_still_detect_drift(self):
        for name, field, branch, key in (
            ('memory_usefulness_feedback', 'usefulness', {'type': 'number', 'minimum': -1, 'maximum': 1}, 'minimum'),
            ('memory_document', 'name', {'type': 'string', 'enum': ['INVALID']}, 'enum'),
            ('memory_ingest_turn', 'retention', {'type': 'string', 'const': 'INVALID'}, 'enum'),
        ):
            tool = {'name': name, 'parameters': {'properties': {
                field: {'anyOf': [{'type': 'null'}, branch]}}}}
            report = check_mcp_type_parity([tool], REGISTRY)
            self.assertFalse(report.ok)
            self.assertIn(key, report.undocumented_gaps[name][field])


@unittest.skipUnless(_MCP_AVAILABLE, 'MCP extra not installed')
class McpValidationTests(unittest.TestCase):
    def test_invalid_constraints_are_rejected_before_dispatch(self):
        cases = (
            ('memory_search_hybrid', {'query': 'x', 'limit': 0}),
            ('memory_search_page', {'query': 'x', 'limit': 101}),
            ('memory_usefulness_feedback', {'attribution_id': 'x', 'usefulness': -0.1}),
            ('memory_usefulness_feedback', {'attribution_id': 'x', 'factuality': 1.1}),
            ('memory_document', {'name': 'OTHER.md'}),
            ('memory_ingest_turn', {'conversation_id': 'c', 'session_id': 's', 'turn_id': 't',
                                    'content': 'x', 'retention': 'no_capture'}),
        )
        with unittest.mock.patch.object(_mcp_module, 'get_service') as service:
            for name, arguments in cases:
                with self.subTest(tool=name, arguments=arguments):
                    with self.assertRaises(_mcp_module.ToolError):
                        asyncio.run(_mcp_module.mcp.call_tool(name, arguments))
            service.assert_not_called()

    def test_nullable_feedback_and_boundary_values_dispatch_unchanged(self):
        service = unittest.mock.Mock()
        service.dispatch.return_value = {'ok': True}
        with unittest.mock.patch.object(_mcp_module, 'get_service', return_value=service):
            for usefulness, factuality in ((None, None), (0.0, 1.0), (1.0, 0.0)):
                asyncio.run(_mcp_module.mcp.call_tool('memory_usefulness_feedback', {
                    'attribution_id': 'x', 'usefulness': usefulness, 'factuality': factuality}))
                service.dispatch.assert_called_with('usefulness_feedback', {
                    'attribution_id': 'x', 'usefulness': usefulness, 'factuality': factuality,
                    'note': '', 'request_id': None})


if __name__ == '__main__':
    unittest.main()
