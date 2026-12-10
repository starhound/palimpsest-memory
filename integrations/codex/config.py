"""Codex (``codex``) MCP configuration adapter.

Codex uses TOML at ``$CODEX_HOME/config.toml``. There is no receipt-backed
surgical editor for TOML, so the managed entry is a delimited
``[mcp_servers.palimpsest]`` block appended verbatim and removed only while
the receipt-owned text is unchanged. Uses stdlib ``tomllib`` on Python 3.11+
and the already-declared ``tomli`` backport on older interpreters.

The managed command is the stable launcher state path, so a relocated
interpreter or checkout is a launcher repair rather than a client-config
rewrite.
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


def _entry(cmd):
    return {'command': cmd[0], 'args': cmd[1:]}


def _command(entry):
    return [entry.get('command'), *entry.get('args', [])]


def _block(cmd):
    return (common.BEGIN + '[mcp_servers.palimpsest]\ncommand = ' + json.dumps(cmd[0])
            + '\nargs = ' + json.dumps(cmd[1:]) + '\n' + common.END)


def _receipt(path):
    return path.with_name(path.name + '.palimpsest-install.json')


def _read_receipt(path):
    receipt = _receipt(path)
    if not receipt.exists(): raise ValueError('no managed installation receipt')
    try:
        record = json.loads(receipt.read_text())
    except (OSError, json.JSONDecodeError):
        raise ValueError('managed installation receipt is unreadable') from None
    if not isinstance(record, dict) or record.get('client') != CLIENT:
        raise ValueError('client mismatch')
    return record


def _backup(path):
    backup = path.with_name(path.name + '.palimpsest-backup')
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup); os.chmod(backup, 0o600)
    return backup


def install(path=None, db=None, namespace=common.DEFAULT_NAMESPACE,
            workspace=common.DEFAULT_WORKSPACE, probe=False, timeout=15, state=None):
    path = Path(path) if path else config_path()
    if path.is_symlink(): raise ValueError('refuse symlink config')
    state = Path(state or common.launcher_state())
    old = path.read_text() if path.exists() else ''
    cmd = common.command(db, namespace, workspace, state)
    tomllib = _tomllib()
    existing = tomllib.loads(old).get(PARENT, {}).get('palimpsest')
    if existing is not None:
        if _receipt(path).exists():
            repair(path=path, probe=probe, timeout=timeout, state=state)
            return path
        raise ValueError('existing Palimpsest entry differs or is not managed; '
                         'remove it explicitly first')
    block = _block(cmd)
    new = old + ('\n' if old and not old.endswith('\n') else '') + block
    tomllib.loads(new)
    common.write_launcher(state)
    _backup(path)
    common.atomic(_receipt(path), json.dumps(
        {'version': 1, 'client': CLIENT, 'owned': block, 'created_map': False}) + '\n')
    common.atomic(path, new); return path


def repair(path=None, probe=True, timeout=15, state=None):
    path = Path(path) if path else config_path()
    if path.is_symlink(): raise ValueError('refuse symlink config')
    state = Path(state or common.launcher_state())
    record = _read_receipt(path)
    text = path.read_text()
    owned = record.get('owned')
    if not isinstance(owned, str) or text.count(owned) != 1:
        raise ValueError('managed entry was changed; refusing to repair or remove')
    tomllib = _tomllib()
    entry = tomllib.loads(text).get(PARENT, {}).get('palimpsest')
    argv = _command(entry) if isinstance(entry, dict) else None
    split = common.split_launcher(argv, state)
    if split is None:
        raise ValueError('unrecognized managed launcher; uninstall and install again')
    _, tail = split
    wanted = [*common.launcher_command(state), *tail]
    # Probe-first retarget of the shared launcher; a no-op when it is current.
    launcher = common.write_launcher(state, probe=probe, timeout=timeout)
    if wanted == argv:
        return {'path': str(path), 'client': CLIENT, 'repaired': False,
                'launcher_state': str(state), 'command': wanted, 'launcher': launcher}
    block = _block(wanted)
    new = text.replace(owned, block, 1)
    tomllib.loads(new)
    _backup(path)
    common.atomic(_receipt(path), json.dumps(
        {'version': 1, 'client': CLIENT, 'owned': block, 'created_map': False}) + '\n')
    common.atomic(path, new)
    return {'path': str(path), 'client': CLIENT, 'repaired': True,
            'previous_command': argv, 'launcher_state': str(state),
            'command': wanted, 'launcher': launcher}


def current(path=None):
    path = Path(path) if path else config_path()
    try:
        _read_receipt(path)
        entry = _tomllib().loads(path.read_text()).get(PARENT, {}).get('palimpsest')
        return _command(entry) if isinstance(entry, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def uninstall(path=None):
    path = Path(path) if path else config_path()
    record = _read_receipt(path); text = path.read_text()
    if text.count(record['owned']) != 1:
        raise ValueError('managed entry was changed; refusing removal')
    new = text.replace(record['owned'], '', 1)
    common.atomic(path, new); _receipt(path).unlink(); return path


def diagnose(path=None, probe=False, timeout=15):
    path = Path(path) if path else config_path()
    try:
        text = path.read_text()
        entry = _tomllib().loads(text).get(PARENT, {}).get('palimpsest')
        if not isinstance(entry, dict): raise ValueError('entry missing')
        cmd = _command(entry)
        if not isinstance(cmd, list) or not cmd or not all(isinstance(v, str) for v in cmd): raise ValueError('invalid command')
        report = {'ok': True, 'client': CLIENT, 'configured': True, 'probe_performed': False, 'client_executable_available': shutil.which(CLIENT) is not None}
        if probe:
            result = common.probe_mcp(cmd, timeout); report.update(result); report['probe_performed'] = True
        return report
    except (OSError, ValueError, TypeError):
        return {'ok': False, 'client': CLIENT, 'configured': False, 'error': 'configuration missing or invalid; no values exposed'}
