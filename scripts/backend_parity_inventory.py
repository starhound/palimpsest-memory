"""Report the registered SQLite MCP surface against OpenSearch authority.

This is acceptance evidence, not a parity implementation. It inspects the
public MCP registry at runtime and the authority's decorated tool definitions;
capability gaps remain explicitly listed until independently verified.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONTRACT = ROOT / "contracts" / "backend_parity_inventory.json"


def _tool_contract(tool):
    if isinstance(tool, dict):
        name = tool["name"]
        schema = tool.get("inputSchema", tool.get("parameters", {}))
    else:
        name = tool.name
        schema = tool.inputSchema
    props = schema.get("properties", {}) if isinstance(schema, dict) else {}
    required = schema.get("required", []) if isinstance(schema, dict) else []
    return {
        "name": name,
        "arguments": sorted(props),
        "required": sorted(required),
    }


def _sorted_tools(tools):
    rows = [_tool_contract(tool) for tool in tools]
    names = [row["name"] for row in rows]
    if len(names) != len(set(names)):
        raise ValueError("tool registration contains duplicate names")
    return sorted(rows, key=lambda row: row["name"])


def build_inventory(*, public_tools, authority_tools, unverified_capabilities):
    """Compare registration names and per-name argument contracts, not counts."""
    public = _sorted_tools(public_tools)
    authority = _sorted_tools(authority_tools)
    public_by_name = {row["name"]: row for row in public}
    authority_by_name = {row["name"]: row for row in authority}
    shared = sorted(public_by_name.keys() & authority_by_name.keys())
    differences = [
        {
            "name": name,
            "public_arguments": public_by_name[name]["arguments"],
            "authority_arguments": authority_by_name[name]["arguments"],
            "public_required": public_by_name[name]["required"],
            "authority_required": authority_by_name[name]["required"],
        }
        for name in shared
        if public_by_name[name] != authority_by_name[name]
    ]
    inventory = {
        "public_tool_names": sorted(public_by_name),
        "authority_tool_names": sorted(authority_by_name),
        "public_only_tools": sorted(public_by_name.keys() - authority_by_name.keys()),
        "authority_only_tools": sorted(authority_by_name.keys() - public_by_name.keys()),
        "shared_name_contract_differences": differences,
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


def _authority_registrations(source):
    """Read decorated tool definitions and their argument signatures from source."""
    tree = ast.parse(source)
    rows = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        registered = any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "tool"
            for decorator in node.decorator_list
        )
        if not registered:
            continue
        args = [arg.arg for arg in node.args.args if arg.arg not in {"self", "cls"}]
        required_count = len(node.args.args) - len(node.args.defaults)
        required = [arg.arg for arg in node.args.args[:required_count]
                    if arg.arg not in {"self", "cls"}]
        # FastMCP infers the public name from this function name.
        rows.append({"name": node.name if node.name.startswith("memory_")
                    else "memory_" + node.name, "inputSchema": {
            "properties": {name: {} for name in args}, "required": required,
        }})
    return rows


def collect_inventory():
    """Collect registered tools without starting services or contacting indexes."""
    from adapters.palimpsest_mcp import mcp as public_mcp

    public_tools = asyncio.run(public_mcp.list_tools())
    authority_source = (ROOT / "adapters" / "opensearch_authority_mcp.py").read_text()
    authority_tools = _authority_registrations(authority_source)
    contract = json.loads(CONTRACT.read_text())
    inventory = build_inventory(
        public_tools=public_tools,
        authority_tools=authority_tools,
        unverified_capabilities=contract["unverified_capabilities"],
    )
    blockers = full_parity_claim_blockers(inventory)
    return {
        "inventory": inventory,
        "full_parity_claim_allowed": not blockers,
        "full_parity_claim_blockers": blockers,
        "scope_note": contract["scope_note"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-full-parity-claim", action="store_true",
                        help="exit nonzero while blockers remain")
    args = parser.parse_args()
    report = collect_inventory()
    print(json.dumps(report, indent=2, sort_keys=True))
    if args.check_full_parity_claim and report["full_parity_claim_blockers"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
