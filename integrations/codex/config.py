"""Codex (``codex``) MCP configuration adapter.

Codex uses TOML at ``$CODEX_HOME/config.toml``. There is no receipt-backed
surgical editor for TOML, so the managed entry is a delimited
``[mcp_servers.palimpsest]`` block appended verbatim and removed only while
the receipt-owned text is unchanged. Uses stdlib ``tomllib`` on Python 3.11+
and the already-declared ``tomli`` backport on older interpreters.
"""
import json
import os
import shutil
from pathlib import Path

from palimpsest import client_setup_common as common

CLIENT = 'codex'
PARENT = 'mcp_servers'


def config_path():
    return Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'config.toml'


def _tomllib():
    try:
        import tomllib
    except ImportError:  # Python < 3.11, tomli is a declared dependency
        import tomli as tomllib
    return tomllib


def install(path=None, db=None, namespace='cloud-hermes/default', workspace='global'):
    path = Path(path) if path else config_path()
    if path.is_symlink(): raise ValueError('refuse symlink config')
    old = path.read_text() if path.exists() else ''
    cmd = common.command(db, namespace, workspace)
    receipt = path.with_name(path.name + '.palimpsest-install.json')
    tomllib = _tomllib()
    data = tomllib.loads(old); existing = data.get(PARENT, {}).get('palimpsest')
    entry = {'command': cmd[0], 'args': cmd[1:]}
    block = common.BEGIN + '[mcp_servers.palimpsest]\ncommand = ' + json.dumps(cmd[0]) + '\nargs = ' + json.dumps(cmd[1:]) + '\n' + common.END
    if existing is not None:
        if existing == entry and receipt.exists(): return path
        raise ValueError('existing Palimpsest entry differs or is not managed; remove it explicitly first')
    new = old + ('\n' if old and not old.endswith('\n') else '') + block
    tomllib.loads(new); owned = block
    backup = path.with_name(path.name + '.palimpsest-backup')
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup); os.chmod(backup, 0o600)
    common.atomic(receipt, json.dumps({'version': 1, 'client': CLIENT, 'owned': owned, 'created_map': False}) + '\n')
    common.atomic(path, new); return path


def uninstall(path=None):
    path = Path(path) if path else config_path()
    receipt = path.with_name(path.name + '.palimpsest-install.json')
    if not receipt.exists(): raise ValueError('no managed installation receipt')
    record = json.loads(receipt.read_text()); text = path.read_text()
    if record['client'] != CLIENT: raise ValueError('client mismatch')
    if text.count(record['owned']) != 1: raise ValueError('managed entry was changed; refusing removal')
    new = text.replace(record['owned'], '', 1)
    common.atomic(path, new); receipt.unlink(); return path


def diagnose(path=None, probe=False, timeout=15):
    path = Path(path) if path else config_path()
    try:
        text = path.read_text()
        entry = _tomllib().loads(text).get(PARENT, {}).get('palimpsest')
        if not isinstance(entry, dict): raise ValueError('entry missing')
        cmd = [entry.get('command'), *entry.get('args', [])]
        if not isinstance(cmd, list) or not cmd or not all(isinstance(v, str) for v in cmd): raise ValueError('invalid command')
        report = {'ok': True, 'client': CLIENT, 'configured': True, 'probe_performed': False, 'client_executable_available': shutil.which(CLIENT) is not None}
        if probe:
            result = common.probe_mcp(cmd, timeout); report.update(result); report['probe_performed'] = True
        return report
    except (OSError, ValueError, TypeError):
        return {'ok': False, 'client': CLIENT, 'configured': False, 'error': 'configuration missing or invalid; no values exposed'}