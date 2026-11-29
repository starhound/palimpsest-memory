"""Public façade over the per-host coding-client configuration adapters.

The reversible install/uninstall/doctor contract is unchanged. Host-specific
configuration shape now lives in ``integrations/<host>/config.py``; shared
JSONC, receipt, atomic-write and MCP-probe policy lives in
:mod:`palimpsest.client_setup_common`. This module only validates the client
name and dispatches, so existing ``palimpsest install|uninstall|doctor`` and
the parent installer keep working without a behavior change.
"""
import importlib

from .client_setup_common import (
    BEGIN, END, atomic, command, edit_json, mask_jsonc, objects, probe_mcp, spans,
)

ADAPTERS = {
    'claude': 'integrations.claude_code',
    'codex': 'integrations.codex',
    'opencode': 'integrations.opencode',
}

__all__ = [
    'ADAPTERS', 'BEGIN', 'END', 'atomic', 'command', 'config_path', 'diagnose',
    'edit_json', 'install', 'mask_jsonc', 'objects', 'probe_mcp', 'spans', 'uninstall',
]


def adapter(client):
    """Return the host adapter package for a supported coding client."""
    try:
        name = ADAPTERS[client]
    except KeyError:
        raise ValueError('unsupported coding client') from None
    return importlib.import_module(name)


def config_path(client):
    return adapter(client).config_path()


def install(client, path=None, db=None, namespace='cloud-hermes/default', workspace='global'):
    return adapter(client).install(path=path, db=db, namespace=namespace, workspace=workspace)


def uninstall(client, path=None):
    return adapter(client).uninstall(path=path)


def diagnose(client, path=None, probe=False, timeout=15):
    return adapter(client).diagnose(path=path, probe=probe, timeout=timeout)