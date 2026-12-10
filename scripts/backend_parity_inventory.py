"""Compare runtime-registered SQLite and OpenSearch MCP input contracts.

This is an inventory and release gate, not behavioral parity evidence. The
behavioral matrix deliberately remains unverified until separately tested.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONTRACT = ROOT / "contracts" / "backend_parity_inventory.json"
_IGNORED_SCHEMA_KEYS = {"description", "title", "$comment", "examples"}
_SCHEMA_MAPS = {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies"}
_SCHEMA_ARRAYS = {"allOf", "anyOf", "oneOf", "prefixItems"}
_SCHEMA_CHILDREN = {
    "additionalProperties", "unevaluatedProperties", "propertyNames", "items", "additionalItems",
    "unevaluatedItems", "contains", "not", "if", "then", "else", "contentSchema",
}


def _tool_contract(tool):
    if isinstance(tool, dict):
        name = tool.get("name")
        schema = tool.get("inputSchema", tool.get("parameters"))
    else:
        name = getattr(tool, "name", None)
        schema = getattr(tool, "inputSchema", None)
    if not isinstance(name, str) or not name:
        raise ValueError("tool registration has invalid or missing name")
    if not isinstance(schema, dict):
        raise ValueError(f"tool {name!r} has invalid or missing input schema")
    return {"name": name, "schema": _normalize_schema(schema)}


def _normalize_schema(value):
    """Keep contract semantics (types/defaults/constraints/nesting), drop prose."""
    if not isinstance(value, dict):
        return value
    normalized = {}
    for key, item in sorted(value.items()):
        if key in _IGNORED_SCHEMA_KEYS:
            continue
        if key in _SCHEMA_MAPS and isinstance(item, dict):
            # Keys in a schema map are user-facing names, not annotations.
            item = {name: _normalize_schema(child) for name, child in sorted(item.items())}
        elif (key in _SCHEMA_ARRAYS or key == "items") and isinstance(item, list):
            item = [_normalize_schema(child) for child in item]
        elif key in _SCHEMA_CHILDREN:
            item = _normalize_schema(item)
        normalized[key] = item
    return normalized


def _literal_equal(left, right):
    # JSON booleans are not numbers, even though bool subclasses int in Python.
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_literal_equal(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_literal_equal(left[k], right[k]) for k in left)
    return left == right


def _sorted_tools(tools, label):
    rows = [_tool_contract(tool) for tool in tools]
    if not rows:
        raise ValueError(f"{label} tool registration is empty")
    names = [row["name"] for row in rows]
    if len(names) != len(set(names)):
        raise ValueError(f"{label} tool registration contains duplicate names")
    return sorted(rows, key=lambda row: row["name"])


def _leaf_differences(left, right, path=""):
    if isinstance(left, dict) and isinstance(right, dict):
        result = []
        for key in sorted(left.keys() | right.keys()):
            child = f"{path}.{key}" if path else key
            if key not in left or key not in right:
                result.append(child)
            else:
                result.extend(_leaf_differences(left[key], right[key], child))
        return result
    if isinstance(left, list) and isinstance(right, list):
        if _literal_equal(left, right):
            return []
        # Arrays like enums/items are atomic schema constraints; retain their path.
        return [path]
    return [] if _literal_equal(left, right) else [path]


def _arguments(schema):
    return sorted(schema.get("properties", {}))


def _required(schema):
    return sorted(schema.get("required", []))


def build_inventory(*, public_tools, authority_tools, unverified_capabilities):
    """Compare registered names and normalized JSON-schema contracts."""
    public = _sorted_tools(public_tools, "public")
    authority = _sorted_tools(authority_tools, "authority")
    public_by_name = {row["name"]: row for row in public}
    authority_by_name = {row["name"]: row for row in authority}
    shared = sorted(public_by_name.keys() & authority_by_name.keys())
    differences = []
    for name in shared:
        public_schema = public_by_name[name]["schema"]
        authority_schema = authority_by_name[name]["schema"]
        paths = _leaf_differences(public_schema, authority_schema)
        if paths:
            differences.append({
                "name": name,
                "differences": paths,
                "public_schema": public_schema,
                "authority_schema": authority_schema,
            })
    inventory = {
        "public_tool_names": sorted(public_by_name),
        "authority_tool_names": sorted(authority_by_name),
        "public_only_tools": sorted(public_by_name.keys() - authority_by_name.keys()),
        "authority_only_tools": sorted(authority_by_name.keys() - public_by_name.keys()),
        "shared_name_contract_differences": differences,
        "counts": {
            "public": len(public), "authority": len(authority), "shared": len(shared),
            "public_only": len(public_by_name.keys() - authority_by_name.keys()),
            "authority_only": len(authority_by_name.keys() - public_by_name.keys()),
            "contract_differences": len(differences),
        },
        "unverified_capabilities": sorted(set(unverified_capabilities)),
    }
    inventory["full_parity_claim_allowed"] = not full_parity_claim_blockers(inventory)
    return inventory


def full_parity_claim_blockers(inventory):
    """A full-parity/GA claim is blocked until every named gap is verified."""
    blockers = [f"unverified capability: {name}"
                for name in inventory["unverified_capabilities"]]
    blockers.extend(f"public-only tool: {name}" for name in inventory["public_only_tools"])
    blockers.extend(f"authority-only tool: {name}" for name in inventory["authority_only_tools"])
    blockers.extend(f"same-name contract differs: {row['name']}"
                    for row in inventory["shared_name_contract_differences"])
    return sorted(blockers)


def _collect_authority_tools(*, opt_in=False):
    """Build the real FastMCP registration without starting or contacting services."""
    from types import SimpleNamespace

    from adapters.opensearch_authority_mcp import (
        AuthorityCredentials,
        create_authority_app,
    )

    store = SimpleNamespace(workspace="inventory", namespace="inventory")
    credentials = AuthorityCredentials("r" * 32, "w" * 32, "inventory")
    options = {}
    if opt_in:
        import tempfile
        from pathlib import Path

        from adapters.opensearch_credential_integration import (
            OpenSearchAuthorityCredentialAdapter,
        )
        from adapters.opensearch_document_runtime import OpenSearchDocumentRuntime
        from palimpsest.native_search_backends import NativeOpenSearchVectorStore
        from palimpsest.opensearch_aggregate import OpenSearchAggregate
        from palimpsest.opensearch_attribution import OpenSearchRetrievalAttribution
        from palimpsest.opensearch_audit import OpenSearchAuditChain
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_candidates import OpenSearchCandidateService
        from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from palimpsest.opensearch_provenance import OpenSearchProvenanceService

        def backend(name):
            return NativeOpenSearchVectorStore('http://127.0.0.1:9', name, 2, auth_mode='none')

        scope = store.namespace, store.workspace
        # Schema listing only; the opted-in conflict generation advertises its
        # reviewed-resolution write, which a v1 index deliberately does not.
        store = OpenSearchAuthority(backend('inventory-authority'),
                                    SimpleNamespace(model_id='inventory'), *scope,
                                    conflict_resolution=True)
        credentials = OpenSearchAuthorityCredentialAdapter(OpenSearchCredentialRegistry(backend('inventory-credentials'), *scope))
        # Source registration only needs callable, scope-bound readers. It
        # never dereferences the operator path while listing schemas.
        with tempfile.TemporaryDirectory() as repository:
            (Path(repository) / '.git').mkdir()
            document_runtime = OpenSearchDocumentRuntime(store.backend, *scope, {
                'sync_state_dir': str(Path(repository) / 'sync-state'),
                'expose_sync_status': True,
                'expose_sync_history': True,
                'repositories': {'fixture': repository}, 'sources': [{
                    'source_id': 'fixture', 'alias': 'fixture', 'ref': 'refs/heads/main',
                    'index': 'inventory-document', 'principal': {'principal_id': 'inventory',
                     'agent': 'inventory', 'deployment': 'inventory', 'workspace': store.workspace},
                }],
            })
        options = {
            'candidate_service': OpenSearchCandidateService(OpenSearchAggregate(backend('inventory-candidates'), *scope)),
            'provenance_service': OpenSearchProvenanceService(backend('inventory-evidence'), *scope),
            'audit_chain': OpenSearchAuditChain(backend('inventory-audit'), *scope),
            'attribution_service': OpenSearchRetrievalAttribution(store, backend('inventory-attribution'), key=bytes(32)),
            'literal_bsc': OpenSearchLiteralBSC(OpenSearchAggregate(backend('inventory-bsc'), *scope), store),
            'document_runtime': document_runtime,
            'enable_exact_revision_metadata': True,
            'enable_relationship_recall': True,
            'enable_native_typo_recall': True,
        }
    app = create_authority_app(store, credentials, **options)
    server = app.state.authority_mcp_server
    return asyncio.run(server.list_tools())


def collect_inventory():
    """Collect both live registration schemas; no service or index is started."""
    from adapters.palimpsest_mcp import mcp as public_mcp

    public_tools = asyncio.run(public_mcp.list_tools())
    authority_tools = _collect_authority_tools()
    contract = json.loads(CONTRACT.read_text())
    inventory = build_inventory(
        public_tools=public_tools,
        authority_tools=authority_tools,
        unverified_capabilities=contract["unverified_capabilities"],
    )
    enabled = build_inventory(public_tools=public_tools, authority_tools=_collect_authority_tools(opt_in=True),
                              unverified_capabilities=contract["unverified_capabilities"])
    blockers = full_parity_claim_blockers(enabled)
    return {
        "inventory": inventory,
        "opt_in_authority_inventory": enabled,
        "full_parity_claim_allowed": not blockers,
        "full_parity_claim_blockers": blockers,
        "scope_note": contract["scope_note"],
        "test_matrix": [
            {"area": capability, "status": "unverified",
             "evidence_required": "backend behavioral contract test"}
            for capability in inventory["unverified_capabilities"]
        ],
        "inventory_note": "Schema/name comparison only; this report does not establish runtime parity.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-full-parity-claim", action="store_true",
                        help="exit nonzero while blockers remain")
    args = parser.parse_args()
    try:
        report = collect_inventory()
    except (ValueError, KeyError, TypeError) as exc:
        parser.error(f"inventory failed closed: {exc}")
    print(json.dumps(report, indent=2, sort_keys=True))
    if args.check_full_parity_claim and report["full_parity_claim_blockers"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
