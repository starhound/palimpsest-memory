"""Public façade over the per-host coding-client configuration adapters.

The reversible install/uninstall/doctor contract is unchanged. Host-specific
configuration shape now lives in ``integrations/<host>/config.py``; shared
JSONC, receipt, atomic-write, launcher-state and MCP-probe policy lives in
:mod:`palimpsest.client_setup_common`. This module only validates the client
name and dispatches, so existing ``palimpsest install|uninstall|doctor``,
``palimpsest-setup`` and the parent installer keep working without a behavior
change.
"""

import importlib

from .client_setup_common import (
    BEGIN,
    DEFAULT_DB,
    DEFAULT_NAMESPACE,
    DEFAULT_WORKSPACE,
    END,
    LAUNCHER_SCHEMA,
    LAUNCHER_STATE_ENV,
    atomic,
    command,
    configured_command,
    edit_json,
    launcher_command,
    launcher_state,
    launcher_text,
    mask_jsonc,
    objects,
    probe_mcp,
    probe_runtime,
    read_state,
    rollback_launcher,
    snapshot_state,
    spans,
    state_schema,
    target,
    write_launcher,
)

ADAPTERS = {
    "claude": "integrations.claude_code",
    "codex": "integrations.codex",
    "opencode": "integrations.opencode",
}

__all__ = [
    "ADAPTERS",
    "BEGIN",
    "DEFAULT_DB",
    "DEFAULT_NAMESPACE",
    "DEFAULT_WORKSPACE",
    "END",
    "LAUNCHER_SCHEMA",
    "LAUNCHER_STATE_ENV",
    "atomic",
    "command",
    "config_path",
    "configured_command",
    "current_command",
    "diagnose",
    "edit_json",
    "install",
    "launcher_command",
    "launcher_state",
    "launcher_text",
    "mask_jsonc",
    "objects",
    "probe_mcp",
    "probe_runtime",
    "read_state",
    "repair",
    "rollback_launcher",
    "snapshot_state",
    "spans",
    "state_schema",
    "target",
    "uninstall",
    "write_launcher",
]


def adapter(client):
    """Return the host adapter package for a supported coding client."""
    try:
        name = ADAPTERS[client]
    except KeyError:
        raise ValueError("unsupported coding client") from None
    return importlib.import_module(name)


def config_path(client):
    return adapter(client).config_path()


def install(
    client,
    path=None,
    db=None,
    namespace=DEFAULT_NAMESPACE,
    workspace=DEFAULT_WORKSPACE,
    *,
    probe=False,
    timeout=15,
    state=None,
):
    return adapter(client).install(
        path=path,
        db=db,
        namespace=namespace,
        workspace=workspace,
        probe=probe,
        timeout=timeout,
        state=state,
    )


def repair(client, path=None, *, probe=True, timeout=15, state=None):
    """Migrate a receipt-owned entry to the stable launcher, probe-first."""
    return adapter(client).repair(path=path, probe=probe, timeout=timeout, state=state)


def current_command(client, path=None):
    return adapter(client).current(path=path)


def uninstall(client, path=None):
    return adapter(client).uninstall(path=path)


def diagnose(client, path=None, probe=False, timeout=15):
    return adapter(client).diagnose(path=path, probe=probe, timeout=timeout)
