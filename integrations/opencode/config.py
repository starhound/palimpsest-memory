"""OpenCode (``opencode``) MCP configuration adapter.

OpenCode stores local MCP servers under ``mcp`` and accepts JSONC comments.
The adapter reads ``OPENCODE_CONFIG`` or the XDG config root and preserves
comments and unrelated keys through the shared JSONC editor. The managed
command is the stable launcher state path, so a relocated interpreter or
checkout is a launcher repair rather than a client-config rewrite.
"""
import os
from pathlib import Path

from palimpsest import client_setup_common as common

CLIENT = 'opencode'
PARENT = 'mcp'


def config_path():
    if os.environ.get('OPENCODE_CONFIG'):
        return Path(os.environ['OPENCODE_CONFIG'])
    root = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'opencode'
    return root / 'opencode.jsonc' if (root / 'opencode.jsonc').exists() else root / 'opencode.json'


def _entry(cmd):
    return {'type': 'local', 'command': cmd, 'enabled': True, 'timeout': 10000}


def _command(entry):
    return entry.get('command')


def install(path=None, db=None, namespace=common.DEFAULT_NAMESPACE,
            workspace=common.DEFAULT_WORKSPACE, probe=False, timeout=15, state=None):
    return common.install_json(CLIENT, PARENT, path or config_path(), _entry, _command,
                               db=db, namespace=namespace, workspace=workspace,
                               probe=probe, timeout=timeout, state=state)


def repair(path=None, probe=True, timeout=15, state=None):
    return common.repair_json(CLIENT, PARENT, path or config_path(), _entry, _command,
                              probe=probe, timeout=timeout, state=state)


def current(path=None):
    return common.configured_command(CLIENT, PARENT, path or config_path(), _command)


def uninstall(path=None):
    return common.uninstall_json(CLIENT, PARENT, path or config_path())


def diagnose(path=None, probe=False, timeout=15):
    return common.diagnose_json(CLIENT, PARENT, path or config_path(), _command,
                                probe=probe, timeout=timeout)
