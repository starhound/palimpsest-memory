"""Generated operation inventory. Coverage is explicit, never inferred across transports."""
import argparse
import ast
from collections import Counter
import json
from pathlib import Path

from contracts.operations import ALIASES, REGISTRY
from palimpsest.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]


def operation_cases():
    """One minimal denial witness per operation/alias, before operation execution."""
    for name in sorted(set(REGISTRY) | set(ALIASES)):
        canonical = ALIASES.get(name, name)
        spec = REGISTRY[canonical]
        yield name, spec, {key: 'fixture' for key in spec.required}


def coverage_inventory():
    tree = ast.parse((ROOT / 'adapters' / 'palimpsest_mcp.py').read_text())
    routed = {node.args[0].value for node in ast.walk(tree)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr == 'dispatch' and node.args and isinstance(node.args[0], ast.Constant)
              and isinstance(node.args[0].value, str)}
    parser = build_parser()
    choices = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices
    cli = {name.replace('-', '_') for name in choices}
    names = set(REGISTRY)
    return {'schema_version': 'authorization-coverage-v1', 'registry_count': len(names),
            'alias_count': len(ALIASES), 'permissions': dict(sorted(Counter(s.permission for s in REGISTRY.values()).items())),
            'principal_optional': sorted(n for n, s in REGISTRY.items() if not s.principal_required),
            'service_denial_operations': sorted(names), 'http_handler_scope_denial_operations': sorted(names),
            'mcp_static_dispatch_operations': sorted(routed & names), 'mcp_not_statically_routed': sorted(names - routed),
            'cli_parser_operations': sorted(cli & names), 'cli_not_exposed': sorted(names - cli),
            'gaps': ['MCP wrappers and CLI are trusted-local, not authenticated remote principals',
                     'HTTP handler tests are in-process, not full wire protocol fuzzing',
                     'provider tests load adapter with a stub MemoryProvider base, not real Hermes discovery',
                     'denial matrix does not establish every operation successful-path authorization',
                     'registry permission classification may be strengthened inside individual handlers',
                     'no universal transport surface: unsupported operations are enumerated']}


if __name__ == '__main__':
    print(json.dumps(coverage_inventory(), indent=2, sort_keys=True))
