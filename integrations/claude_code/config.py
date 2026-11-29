"""Claude Code (``claude``) MCP configuration adapter.

Claude Code stores stdio servers under ``mcpServers`` in ``.claude.json``.
Respect the host's ``CLAUDE_CONFIG_DIR`` override exactly as before.
"""
import os
from pathlib import Path

from palimpsest import client_setup_common as common

CLIENT = 'claude'
PARENT = 'mcpServers'


def config_path():
    directory = os.environ.get('CLAUDE_CONFIG_DIR')
    return Path(directory) / '.claude.json' if directory else Path.home() / '.claude.json'


def _entry(cmd):
    return {'command': cmd[0], 'args': cmd[1:], 'type': 'stdio'}


def _command(entry):
    return [entry.get('command'), *entry.get('args', [])]


def install(path=None, db=None, namespace='cloud-hermes/default', workspace='global'):
    return common.install_json(CLIENT, PARENT, path or config_path(), _entry,
                               db=db, namespace=namespace, workspace=workspace)


def uninstall(path=None):
    return common.uninstall_json(CLIENT, PARENT, path or config_path())


def diagnose(path=None, probe=False, timeout=15):
    return common.diagnose_json(CLIENT, PARENT, path or config_path(), _command,
                                probe=probe, timeout=timeout)