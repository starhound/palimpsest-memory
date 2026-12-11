"""Claude Code (``claude``) MCP configuration adapter.

Claude Code stores stdio servers under ``mcpServers`` in ``.claude.json``.
Respect the host's ``CLAUDE_CONFIG_DIR`` override exactly as before. The
managed command is the stable launcher state path, so a relocated interpreter
or checkout is a launcher repair rather than a client-config rewrite.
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
