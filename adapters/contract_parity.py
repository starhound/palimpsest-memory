"""Cross-surface schema parity contract for all Palimpsest adapter surfaces.

This module is read-only with respect to the MCP adapter: it inspects declared
tool schemas via the standard MCP list_tools interface without modifying them.
It validates required/optional bounds, read/write classification, and explicit
refusal fields against contracts.operations.REGISTRY.

Surfaces covered:
  - Hermes provider (adapters/hermes.py TOOLS, validated by context_schema)
  - MCP adapter (adapters/palimpsest_mcp.py, validated here)

Dependency-free: no Hermes, no MCP server, no network calls.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


# ---------------------------------------------------------------------------
# MCP name resolution
#
# MCP tool names do not always strip cleanly to REGISTRY operation names.
# Each entry below is reviewed; undocumented deviations fail validation.
# ---------------------------------------------------------------------------

# Tools that combine two or more operations into one compound wrapper.
# These cannot be validated field-by-field against a single REGISTRY entry.
MCP_COMPOUND_TOOLS: dict[str, tuple[str, ...]] = {
    'memory_canary_status': ('canaries', 'canary_alerts'),
}

# Tools whose MCP name does not follow the standard prefix-strip convention.
# Documented reasons are required; undocumented deviations fail validation.
MCP_NAME_EXCEPTIONS: dict[str, str] = {
    # 'memory_working_*' strips to 'working_add/get/clear' but the canonical
    # operations are 'working_memory_add/get/clear' (double-word noun).
    # The MCP wrapper uses a shorter user-facing name; the mapping is explicit.
    'memory_working_add':   'working_memory_add',
    'memory_working_get':   'working_memory_get',
    'memory_working_clear': 'working_memory_clear',
    # 'memory_clarification' maps to 'enqueue_clarification' (action verb form).
    # The MCP surface uses the noun form; also documented in context_schema.
    'memory_clarification': 'enqueue_clarification',
    # 'memory_entities' maps to 'entity_facts' (data noun form).
    'memory_entities':      'entity_facts',
}

# Refusal fields: present in the MCP tool schema so callers see them, but
# the wrapper raises UnsupportedArgument when they are actually supplied.
# These fields must not silently disappear; each refusal must be explicit.
# This extends context_schema.REFUSAL_FIELDS to the full MCP surface.
from contracts.operations import REFUSAL_ARGUMENT_METADATA
MCP_REFUSAL_FIELDS: dict[str, frozenset] = {
    'memory_' + operation: frozenset(fields)
    for operation, fields in REFUSAL_ARGUMENT_METADATA.items()
}

# Provider narrowings: where the MCP surface is explicitly stricter or
# provides defaults for REGISTRY-required fields.  Each entry is documented;
# undocumented divergences cause validation to fail.
#
# Format: mcp_tool_name -> {field: (mcp_treatment, registry_treatment, reason)}
MCP_PROVIDER_NARROWINGS: dict[str, dict[str, tuple[str, str, str]]] = {
    # session_open: REGISTRY allows session_id to be omitted (auto-generated).
    # MCP provider requires explicit session_id so callers always supply a
    # stable, memorable identifier rather than relying on opaque auto-IDs.
    'memory_session_open': {
        'session_id': (
            'required',
            'optional',
            'provider narrows to explicit session_id; auto-generation not via MCP',
        ),
    },
    # session_port (OpenMemory) was retired in 0.6.0; its native replacements
    # session_export/session_import expose exactly the REGISTRY arguments.
    # embed_current_memories: REGISTRY marks limit as required (dispatch
    # enforces it; no server-side default exists).  MCP provides limit=1000
    # as a safe caller default so backfill requests do not need to supply one.
    'memory_embed_current_memories': {
        'limit': (
            'optional_with_default',
            'required',
            'provider supplies limit=1000; dispatch still enforces presence',
        ),
    },
}


# ---------------------------------------------------------------------------
# MCP schema type gaps: only individually reviewed, unresolved differences may
# be listed here. The 41 original constraints were verified against the live
# generated schemas and ARGUMENT_METADATA before removal. Annotated/Field and
# Literal now express them in the adapter; missing constraints still fail.
#
# Format: mcp_tool_name -> {field -> {constraint -> (mcp_value, canon_value, reason)}}
# mcp_value of None means the constraint is absent from the MCP schema.
# ---------------------------------------------------------------------------
MCP_SCHEMA_TYPE_GAPS: dict[str, dict[str, dict[str, tuple]]] = {}

# Compound tool read-only contract: every operation in a compound tool must
# be non-mutating so the aggregate tool is safe to call without write authority.
# This is asserted by check_mcp_compound_tool_integrity.
MCP_COMPOUND_TOOL_READ_ONLY_CONTRACT: dict[str, bool] = {
    'memory_canary_status': True,  # both canaries and canary_alerts are read-only
}


def resolve_mcp_to_canon(
    mcp_name: str,
    registry: dict,
) -> tuple[Optional[str], str]:
    """Return (canonical_op_name, via) for an MCP tool name.

    Resolution order:
      1. Compound tools  -> (None, 'compound')   validated separately.
      2. Explicit name exceptions  -> ('op', 'exception')
      3. Standard prefix strip (memory_/semantic_/code_) then REGISTRY lookup.
      4. Alias lookup on the stripped form.
      5. Unresolvable  -> (None, 'unresolvable')  treated as failure.
    """
    if mcp_name in MCP_COMPOUND_TOOLS:
        return None, 'compound'
    if mcp_name in MCP_NAME_EXCEPTIONS:
        canon = MCP_NAME_EXCEPTIONS[mcp_name]
        return (canon, 'exception') if canon in registry else (None, 'unresolvable')
    from contracts.operations import ALIASES
    for prefix in ('memory_', 'semantic_', 'code_', ''):
        short = mcp_name.removeprefix(prefix)
        if short in registry:
            return short, 'direct'
        if short in ALIASES:
            return ALIASES[short], 'alias'
    return None, 'unresolvable'


@dataclass
class McpParityReport:
    """Results of validating the MCP surface against REGISTRY."""
    unresolvable_tools: list = field(default_factory=list)
    undocumented_extra_fields: dict = field(default_factory=dict)
    undocumented_extra_required: dict = field(default_factory=dict)
    undocumented_missing_required: dict = field(default_factory=dict)
    ok: bool = True

    def __bool__(self) -> bool:
        return self.ok


def check_mcp_schema_parity(tools, registry) -> McpParityReport:
    """Validate MCP declared schemas read-only against REGISTRY contracts.

    tools: list of Tool objects from mcp.mcp.list_tools() or dicts with
           'name' and 'parameters' keys.
    registry: contracts.operations.REGISTRY.

    For each resolvable tool:
      - All exposed fields must be in REGISTRY.args, MCP_REFUSAL_FIELDS, or
        in a documented MCP_PROVIDER_NARROWINGS entry.
      - No field may be marked required in MCP when REGISTRY does not require
        it, unless it is in a documented provider narrowing.
      - No REGISTRY-required field may be absent from the schema unless it is
        in a documented optional_with_default narrowing.
    """
    report = McpParityReport()

    for tool in tools:
        # Accept both FastMCP Tool objects and plain dicts (test fixtures).
        if isinstance(tool, dict):
            name = tool['name']
            schema = tool.get('parameters', {})
        else:
            name = tool.name
            schema = tool.inputSchema

        props = set(schema.get('properties', {}).keys())
        mcp_required = set(schema.get('required', []))

        canon, via = resolve_mcp_to_canon(name, registry)
        if via == 'compound':
            continue
        if canon is None:
            report.unresolvable_tools.append(name)
            report.ok = False
            continue

        spec = registry[canon]
        refusals = MCP_REFUSAL_FIELDS.get(name, frozenset())
        narrowings = MCP_PROVIDER_NARROWINGS.get(name, {})
        narrowing_optional_defaults = {
            f for f, (mcp_t, _, _) in narrowings.items()
            if mcp_t == 'optional_with_default'
        }
        narrowing_extra_required = {
            f for f, (mcp_t, reg_t, _) in narrowings.items()
            if mcp_t == 'required' and reg_t == 'optional'
        }

        # Fields present in MCP schema but not in REGISTRY, not refusals,
        # and not in a documented narrowing.
        truly_extra = props - spec.args - refusals - set(narrowings)
        if truly_extra:
            report.undocumented_extra_fields[name] = sorted(truly_extra)
            report.ok = False

        # MCP marks a field required that REGISTRY does not, without a
        # documented provider narrowing.
        undoc_extra_req = mcp_required - spec.required - narrowing_extra_required
        if undoc_extra_req:
            report.undocumented_extra_required[name] = sorted(undoc_extra_req)
            report.ok = False

        # REGISTRY requires a field that MCP does not expose as required,
        # and it is not covered by an optional_with_default narrowing.
        undoc_miss_req = spec.required - mcp_required - narrowing_optional_defaults
        if undoc_miss_req:
            report.undocumented_missing_required[name] = sorted(undoc_miss_req)
            report.ok = False

    return report


# ---------------------------------------------------------------------------
# Type/bounds/enum parity against ARGUMENT_METADATA
# ---------------------------------------------------------------------------

def _extract_mcp_effective_schema(prop_schema: dict) -> dict:
    """Normalize a nullable schema and singleton Literal's const constraint."""
    if 'anyOf' in prop_schema:
        parts = [x for x in prop_schema['anyOf'] if x.get('type') != 'null']
        # Only the explicit single-value/null wrapper is presentation-only.
        nullable = len(parts) == 1 and len(prop_schema['anyOf']) == 2
        result = dict(parts[0]) if nullable else {}
        if nullable:
            result.update({k: v for k, v in prop_schema.items() if k != 'anyOf'})
    else:
        result = dict(prop_schema)
    if 'const' in result and 'enum' not in result:
        result['enum'] = [result['const']]
    return result


def _schema_differences(actual, expected, path=''):
    """Yield canonical constraint drift recursively; ignore presentation-only keys.

    Additional provider restrictions need an exact reviewed MCP_SCHEMA_TYPE_GAPS
    entry, not a blanket allowance for weaker or stronger canonical constraints.
    Defaults are compared only when canonical metadata explicitly supplies one.
    """
    actual = _extract_mcp_effective_schema(actual)
    for key, wanted in expected.items():
        location = path + key
        value = actual.get(key)
        if key == 'properties':
            for name, child in wanted.items():
                if name not in (value or {}):
                    yield location + '.' + name, None, child
                else:
                    yield from _schema_differences(value[name], child, location + '.' + name + '.')
            for name in (value or {}).keys() - wanted.keys():
                yield location + '.' + name, value[name], None
        elif key == 'items' or (key == 'additionalProperties' and isinstance(wanted, dict)):
            if isinstance(value, dict):
                yield from _schema_differences(value, wanted, location + '.')
            else:
                yield location, value, wanted
        else:
            if key in {'enum', 'required'}:
                value = sorted(value) if value is not None else None
                wanted = sorted(wanted)
            if value != wanted:
                yield location, value, wanted
    # No nested required keys may be silently added to optional canonical fields.
    if 'properties' in expected and 'required' not in expected and actual.get('required'):
        yield path + 'required', sorted(actual['required']), []


@dataclass
class McpTypeParityReport:
    """Results of comparing MCP declared schemas against ARGUMENT_METADATA types/bounds/enums.

    undocumented_gaps: tool -> {field -> {constraint -> (mcp_val, canon_val)}}
        Gaps found in the live MCP schema that are NOT in MCP_SCHEMA_TYPE_GAPS.
    documented_gaps_changed: tool -> {field -> {constraint -> (mcp_val, expected_mcp, canon_val)}}
        Entries in MCP_SCHEMA_TYPE_GAPS whose mcp_value no longer matches reality
        (e.g. the adapter was updated to add bounds but the table was not updated).
    stale_gap_entries: list of (tool, field, constraint) present in MCP_SCHEMA_TYPE_GAPS
        but not observed in the live schema comparison (gap was fixed upstream).
    ok: bool
    """
    undocumented_gaps: dict = field(default_factory=dict)
    documented_gaps_changed: dict = field(default_factory=dict)
    stale_gap_entries: list = field(default_factory=list)
    empty_schema: bool = False
    ok: bool = True

    def __bool__(self) -> bool:
        return self.ok


def check_mcp_type_parity(tools, registry) -> McpTypeParityReport:
    """Compare MCP declared schemas against ARGUMENT_METADATA types, bounds, and enums.

    This check surfaces the gap between what FastMCP auto-generates from Python
    type annotations and what the canonical ARGUMENT_METADATA specifies.

    For each tool/field pair covered by ARGUMENT_METADATA (including optional
    fields), compare canonical constraints recursively: properties, required,
    items, pattern, additionalProperties, enums, bounds and explicit defaults.
    Nullable single-value wrappers and singleton const/enum are normalized.
    Missing metadata is not certified; this is not an all-admin-schema audit.
      - Every entry in MCP_SCHEMA_TYPE_GAPS whose recorded mcp_value no longer
        matches the live schema is a stale/changed entry and causes ok=False.

    Compound tools and unresolvable tools are skipped (handled elsewhere).
    """
    from contracts.operations import ARGUMENT_METADATA, REFUSAL_ARGUMENT_METADATA

    report = McpTypeParityReport()

    # Build a fast lookup: tool_name -> inputSchema properties
    tool_props: dict[str, dict] = {}
    for tool in tools:
        if isinstance(tool, dict):
            name = tool['name']
            schema = tool.get('parameters', {})
        else:
            name = tool.name
            schema = tool.inputSchema
        tool_props[name] = schema.get('properties', {})

    if not tool_props:
        report.empty_schema = True
        report.ok = False

    # Track which (tool, field, constraint) triples we observe during comparison.
    observed_constraints: set = set()

    for name, props in tool_props.items():
        canon, via = resolve_mcp_to_canon(name, registry)
        if via == 'compound' or canon is None:
            continue
        if canon not in ARGUMENT_METADATA:
            continue

        # Refusal presentation is checked too, without admitting it at runtime.
        meta = {**ARGUMENT_METADATA[canon], **REFUSAL_ARGUMENT_METADATA.get(canon, {})}
        documented = MCP_SCHEMA_TYPE_GAPS.get(name, {})

        for field_name, canonical_arg in meta.items():
            canon_schema = canonical_arg.to_schema()
            differences = (_schema_differences(props[field_name], canon_schema)
                           if field_name in props else [('field', None, canon_schema)])
            for ck, mcp_val, canon_val in differences:
                observed_constraints.add((name, field_name, ck))

                # There is a gap.  Is it documented?
                doc_field = documented.get(field_name, {})
                if ck in doc_field:
                    # Documented: verify the recorded mcp_value still matches reality.
                    recorded_mcp_val, recorded_canon_val, _ = doc_field[ck]
                    # Normalize enum for comparison
                    if ck == 'enum':
                        recorded_mcp_cmp = sorted(recorded_mcp_val) if recorded_mcp_val else None
                    else:
                        recorded_mcp_cmp = recorded_mcp_val
                    if recorded_mcp_cmp != mcp_val or recorded_canon_val != canon_val:
                        # The adapter was updated; the documented entry is now wrong.
                        report.documented_gaps_changed.setdefault(name, {}).setdefault(field_name, {})[ck] = (
                            mcp_val, recorded_mcp_val, canon_val)
                        report.ok = False
                else:
                    # Undocumented gap.
                    report.undocumented_gaps.setdefault(name, {}).setdefault(field_name, {})[ck] = (
                        mcp_val, canon_val)
                    report.ok = False

    # Check for stale entries in MCP_SCHEMA_TYPE_GAPS (gaps that no longer exist).
    for tool_name, fields in MCP_SCHEMA_TYPE_GAPS.items():
        for field_name, constraints in fields.items():
            for ck in constraints:
                if (tool_name, field_name, ck) not in observed_constraints:
                    # Either the tool is absent from live schema, the field is absent,
                    # or the gap was fixed.  Either way the table entry is stale.
                    report.stale_gap_entries.append((tool_name, field_name, ck))
                    report.ok = False

    return report


# ---------------------------------------------------------------------------
# Read/write annotation parity: readOnlyHint vs REGISTRY.mutating
# ---------------------------------------------------------------------------

@dataclass
class McpAnnotationParityReport:
    """Results of comparing MCP tool readOnlyHint annotations against REGISTRY.

    missing_annotation: list of tool names where readOnlyHint is absent.
    wrong_read_only_hint: dict of tool_name -> (mcp_hint, expected_hint)
        where the annotation is present but wrong relative to REGISTRY.mutating.
    ok: bool — False when a resolvable or compound tool lacks readOnlyHint or
        declares the wrong value. Mutating operations must explicitly use False.
    """
    missing_annotation: list = field(default_factory=list)
    wrong_read_only_hint: dict = field(default_factory=dict)
    ok: bool = True

    def __bool__(self) -> bool:
        return self.ok


def check_mcp_annotation_parity(tools, registry) -> McpAnnotationParityReport:
    """Check that MCP tools declare readOnlyHint consistent with REGISTRY.mutating.

    A tool is expected to have readOnlyHint=True when REGISTRY[canon].mutating
    is False, and readOnlyHint=False when mutating is True. Compound tools use
    all constituent operations; missing constituents cannot certify read-only.
    """
    report = McpAnnotationParityReport()

    for tool in tools:
        if isinstance(tool, dict):
            name = tool['name']
            annotations = tool.get('annotations') or {}
        else:
            name = tool.name
            annotations = tool.annotations  # may be None

        canon, via = resolve_mcp_to_canon(name, registry)
        if via == 'compound':
            expected_hint = all(
                op in registry and not registry[op].mutating
                for op in MCP_COMPOUND_TOOLS[name]
            )
        elif canon is None:
            continue
        else:
            expected_hint = not registry[canon].mutating

        # Extract readOnlyHint from annotations (None, dict, or ToolAnnotations obj)
        if annotations is None:
            actual_hint = None
        elif isinstance(annotations, dict):
            actual_hint = annotations.get('readOnlyHint')
        else:
            actual_hint = getattr(annotations, 'readOnlyHint', None)

        if actual_hint is None:
            # Annotation entirely absent — document which tool and what it should be.
            report.missing_annotation.append(name)
            report.ok = False
        elif actual_hint != expected_hint:
            report.wrong_read_only_hint[name] = (actual_hint, expected_hint)
            report.ok = False

    return report


# ---------------------------------------------------------------------------
# Compound tool integrity: verify constituent ops and schema shape
# ---------------------------------------------------------------------------

@dataclass
class McpCompoundToolReport:
    """Results of validating compound MCP tools."""
    missing_compound_tools: list = field(default_factory=list)
    non_read_only_constituent_ops: dict = field(default_factory=dict)
    ok: bool = True

    def __bool__(self) -> bool:
        return self.ok


def check_mcp_compound_tool_integrity(tools, registry) -> McpCompoundToolReport:
    """Verify compound tools exist in live schema and their constituent ops are read-only.

    Compound tools combine multiple REGISTRY operations into a single MCP tool.
    This check ensures:
      1. Every compound tool declared in MCP_COMPOUND_TOOLS is actually present
         in the live MCP schema (not silently dropped).
      2. All constituent REGISTRY operations are non-mutating, so the compound
         tool is safe to call without write authority.
    """
    report = McpCompoundToolReport()

    live_names = {
        (t['name'] if isinstance(t, dict) else t.name)
        for t in tools
    }

    for mcp_name, ops in MCP_COMPOUND_TOOLS.items():
        if mcp_name not in live_names:
            report.missing_compound_tools.append(mcp_name)
            report.ok = False
            continue

        bad_ops = [
            op for op in ops
            if op in registry and registry[op].mutating
        ]
        if bad_ops:
            report.non_read_only_constituent_ops[mcp_name] = bad_ops
            report.ok = False

    return report
