"""Launcher state and ``repair`` for a managed Palimpsest MCP runtime.

Clients keep a fixed entry (``<venv>/bin/python -I -X utf8 -m adapters.palimpsest_mcp``).
The launcher records which interpreter that entry must resolve to, so an upgraded
runtime can be adopted without rewriting any client configuration.

``repair`` re-points the recorded target atomically, and only after three ordered
tiers:

1. static preflight - read-only metadata: venv layout, exactly one distribution
   for the runtime, no other distribution claiming a top-level package the
   runtime owns, and a declared MCP SDK range that the installed SDK satisfies.
   Nothing is executed, so a broken candidate cannot run code before it is
   rejected.
2. viability - the recorded entry must start and report its own prefix.
3. handshake - a bounded MCP ``initialize`` against a disposable database.

Ordering, not sandboxing: the viability probe and handshake do execute the
candidate. Repair accepts a locally trusted replacement venv; it cannot make a
hostile one safe.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STATE_VERSION = 1
DEFAULT_STATE = Path.home() / '.local/share/palimpsest/launcher.json'
MODULE = 'adapters.palimpsest_mcp'
ENTRY_DIST = 'palimpsest-memory'
INTERPRETER_FLAGS = ('-I', '-X', 'utf8')
DEFAULT_TIMEOUT = 5.0
REQUIRED_TOP_LEVEL = 'adapters'


class LauncherError(RuntimeError):
    """Repair refused: the candidate or the state is not usable as-is."""


# --------------------------------------------------------------------------- state

def state_path(path=None) -> Path:
    return Path(path or os.environ.get('PALIMPSEST_LAUNCHER_STATE') or DEFAULT_STATE)


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise LauncherError(f'refusing symlinked launcher state: {path}')


def read_state(path=None) -> dict:
    path = state_path(path)
    _reject_symlink(path)
    if not path.exists():
        return {'version': STATE_VERSION, 'generation': 0, 'target': None}
    try:
        state = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise LauncherError(f'cannot read launcher state {path}: {exc}') from None
    if not isinstance(state, dict):
        raise LauncherError(f'launcher state {path} is not an object')
    version = state.get('version')
    if version != STATE_VERSION:
        raise LauncherError(f'launcher state {path} has unsupported version {version!r}; '
                            f'this Palimpsest understands version {STATE_VERSION} only')
    state.setdefault('generation', 0)
    state.setdefault('target', None)
    return state


@contextlib.contextmanager
def _write_lock(path: Path):
    """Exclusive lock beside the state file; the file itself persists by design."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = path.with_name(path.name + '.lock')
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def write_state(path, target: dict, *, expected_generation: int) -> dict:
    """Write atomically, refusing to clobber a newer state written meanwhile."""
    path = state_path(path)
    _reject_symlink(path)
    with _write_lock(path):
        current = read_state(path)
        if current['generation'] != expected_generation:
            raise LauncherError(f'launcher state {path} changed during repair '
                                f'(expected generation {expected_generation}, found {current["generation"]})')
        state = {'version': STATE_VERSION, 'generation': expected_generation + 1, 'target': target}
        payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + '\n'
        fd, staged = tempfile.mkstemp(prefix='.palimpsest-state-', dir=path.parent)
        try:
            with os.fdopen(fd, 'w') as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(staged, 0o600)
            os.replace(staged, path)
        finally:
            if os.path.exists(staged):
                os.unlink(staged)
        return state


def lock_is_held(path=None) -> bool:
    """Diagnostic helper: True when another process holds the write lock."""
    path = state_path(path)
    lock = path.with_name(path.name + '.lock')
    if not lock.exists():
        return False
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# ---------------------------------------------------------------------- candidate

def venv_prefix() -> Path:
    """The venv repair is running from; never the interpreter it resolved through."""
    prefix = Path(sys.prefix)
    base = Path(getattr(sys, 'base_prefix', sys.prefix))
    if prefix == base:
        raise LauncherError('repair must run from inside the replacement venv '
                            f'(current interpreter is not virtualised: prefix={prefix})')
    return prefix


def entry_path(prefix) -> Path:
    prefix = Path(prefix)
    if os.name != 'posix':
        raise LauncherError('the launcher records a POSIX venv entry '
                            '(<prefix>/bin/python); Windows Scripts/python.exe is not supported yet')
    entry = prefix / 'bin' / 'python'
    if not entry.exists():
        raise LauncherError(f'venv has no python entry at {entry}')
    return entry


def _pyvenv(prefix: Path) -> dict:
    cfg = prefix / 'pyvenv.cfg'
    if not cfg.is_file():
        raise LauncherError(f'ambiguous layout: {prefix} has no pyvenv.cfg')
    values = {}
    for line in cfg.read_text(errors='replace').splitlines():
        if '=' in line:
            key, _, value = line.partition('=')
            values[key.strip().lower()] = value.strip()
    executable = values.get('executable')
    if executable and not Path(executable).exists():
        raise LauncherError(f'ambiguous layout: pyvenv.cfg names a missing executable {executable}')
    if values.get('include-system-site-packages', 'false').lower() == 'true':
        raise LauncherError('ambiguous layout: include-system-site-packages = true lets the entry '
                            'resolve packages outside this venv; refusing to record it')
    return values


def site_packages(prefix: Path) -> Path:
    found = sorted(prefix.glob('lib/python*/site-packages'))
    if len(found) != 1:
        names = ', '.join(str(p) for p in found) or 'none'
        raise LauncherError(f'ambiguous layout: expected one site-packages under {prefix}, found {names}')
    return found[0]


def _dist_infos(sp: Path, name: str) -> list:
    return sorted(sp.glob(f"{name.replace('-', '_')}-*.dist-info"))


def _metadata(dist_info: Path) -> dict:
    meta = dist_info / 'METADATA'
    if not meta.is_file():
        raise LauncherError(f'malformed metadata: {dist_info.name} has no METADATA')
    headers = {'requires': []}
    for line in meta.read_text(errors='replace').splitlines():
        if not line.strip():
            break
        key, _, value = line.partition(':')
        key = key.strip().lower()
        if key == 'version':
            headers['version'] = value.strip()
        elif key == 'requires-dist':
            headers['requires'].append(value.strip())
    if not headers.get('version'):
        raise LauncherError(f'malformed metadata: {dist_info.name} declares no Version')
    return headers


def top_levels(dist_info: Path) -> set:
    """Claimed top-level names, from top_level.txt or the RECORD fallback."""
    names_file = dist_info / 'top_level.txt'
    if names_file.is_file():
        names = {line.strip() for line in names_file.read_text(errors='replace').splitlines() if line.strip()}
        if names:
            return names
    record = dist_info / 'RECORD'
    if record.is_file():
        names = set()
        for line in record.read_text(errors='replace').splitlines():
            path = line.split(',')[0].strip()
            if not path or path.startswith('..'):
                continue
            head = path.split('/')[0]
            if head.endswith('.dist-info') or head == '__pycache__':
                continue
            names.add(head)
        if names:
            return names
    raise LauncherError(f'malformed metadata: {dist_info.name} lists neither top_level.txt nor a usable RECORD')


def _owners(sp: Path) -> dict:
    owners = {}
    for dist_info in sorted(sp.glob('*.dist-info')):
        for name in top_levels(dist_info):
            owners.setdefault(name, []).append(dist_info.name.split('-')[0])
    return owners


_SPEC = re.compile(r'^(===|==|!=|<=|>=|~=|<|>)\s*([0-9][0-9A-Za-z.*+!-]*)$')


def _release(text: str) -> tuple:
    parts = re.findall(r'\d+', text.split('+')[0])
    return tuple(int(p) for p in parts[:3]) + (0,) * (3 - min(3, len(parts)))


def _satisfies(version: str, spec: str) -> bool:
    have = _release(version)
    for clause in spec.split(','):
        clause = clause.strip()
        if not clause:
            continue
        found = _SPEC.match(clause)
        if not found:
            raise LauncherError(f'unparseable version constraint {clause!r}')
        operator, wanted = found.groups()
        want = _release(wanted)
        if operator in ('==', '===') and not (have == want or version == wanted):
            return False
        if operator == '!=' and have == want:
            return False
        if operator == '>=' and have < want:
            return False
        if operator == '<=' and have > want:
            return False
        if operator == '>' and have <= want:
            return False
        if operator == '<' and have >= want:
            return False
        if operator == '~=' and not (have >= want and have[:2] == want[:2]):
            return False
    return True


_DIST_NAME = re.compile(r'^([A-Za-z0-9][A-Za-z0-9._-]*)')


def _mcp_requirement(requires: list):
    """Extra-qualified requirements are the only place MCP SDK pins live."""
    for raw in requires:
        requirement, _, marker = raw.partition(';')
        requirement = requirement.strip()
        found = _DIST_NAME.match(requirement)
        if not found:
            raise LauncherError(f'malformed requirement {raw!r}')
        if found.group(1).lower().replace('_', '-') != 'mcp':
            continue
        marker = marker.strip()
        if marker and 'extra' not in marker:
            continue
        spec = requirement[found.end():].strip().strip('()').strip()
        return spec or None
    return None


def preflight(prefix) -> dict:
    """Static, execution-free checks. Returns the target record on success."""
    prefix = Path(prefix)
    entry = entry_path(prefix)
    _pyvenv(prefix)
    sp = site_packages(prefix)
    infos = _dist_infos(sp, ENTRY_DIST)
    if not infos:
        raise LauncherError(f'no {ENTRY_DIST} distribution in {sp}')
    if len(infos) > 1:
        raise LauncherError('ambiguous layout: several '
                            f'{ENTRY_DIST} dist-info directories ({", ".join(i.name for i in infos)})')
    meta = _metadata(infos[0])
    owners = _owners(sp)
    for name in sorted(top_levels(infos[0])):
        claimants = owners.get(name, [])
        if len(claimants) > 1:
            raise LauncherError(f'collision: top-level package {name!r} is claimed by '
                                f'{", ".join(sorted(set(claimants)))}; refusing to record this runtime')
    if REQUIRED_TOP_LEVEL not in owners:
        raise LauncherError(f'malformed install: no {REQUIRED_TOP_LEVEL!r} top-level package in {sp}')

    spec = _mcp_requirement(meta['requires'])
    sdks = _dist_infos(sp, 'mcp')
    if not sdks:
        raise LauncherError('mcp not installed (required by palimpsest-mcp)')
    if len(sdks) > 1:
        raise LauncherError('ambiguous layout: several mcp dist-info directories '
                            f'({", ".join(i.name for i in sdks)})')
    sdk_version = _metadata(sdks[0])['version']
    if spec and not _satisfies(sdk_version, spec):
        raise LauncherError(f'candidate exited before initialize (mcp {sdk_version} installed; '
                            f'palimpsest requires {spec})')
    return {'entry': str(entry), 'prefix': str(prefix), 'module': MODULE,
            'installed_version': meta['version'], 'mcp_version': sdk_version}


# ---------------------------------------------------------------------- execution

def _clean_env() -> dict:
    env = {'HOME': str(Path.home()), 'PATH': '/usr/bin:/bin', 'TMPDIR': os.environ.get('TMPDIR', '/tmp')}
    return env


def viability(entry, prefix, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """The recorded entry must start and agree about which venv it belongs to."""
    proc = subprocess.run([str(entry), *INTERPRETER_FLAGS, '-c',
                           'import sys; print(sys.prefix)'],
                          capture_output=True, text=True, env=_clean_env(), timeout=timeout)
    reported = proc.stdout.strip()
    if proc.returncode != 0 or reported != str(prefix):
        detail = (proc.stderr.strip().splitlines() or [''])[-1][:200]
        raise LauncherError(f'candidate interpreter is not viable '
                            f'(exit {proc.returncode}, prefix {reported or "unreported"}): {detail}')
    return {'prefix': reported}


def handshake(entry, db, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Bounded MCP initialize; classifies early exit, bad handshake, timeout."""
    cmd = [str(entry), *INTERPRETER_FLAGS, '-m', MODULE,
           '--db', str(db), '--namespace', 'repair/probe', '--workspace', 'global']
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=_clean_env(),
                            start_new_session=True)
    stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
    if stdin is None or stdout is None or stderr is None:  # pragma: no cover - PIPE guarantees text streams
        raise LauncherError('failed to open launcher pipes')
    outcome = {'class': 'timeout', 'exit': None}
    try:
        try:
            stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                                    'params': {'protocolVersion': '2024-11-05', 'capabilities': {},
                                               'clientInfo': {'name': 'palimpsest-repair',
                                                              'version': '1'}}}) + '\n')
            stdin.flush()
        except (BrokenPipeError, OSError):
            outcome['class'] = 'early_exit'
            outcome['exit'] = proc.wait(timeout=2)
            return outcome
        remaining = max(0.0, deadline - time.monotonic())
        ready, _, _ = select.select([stdout], [], [], remaining)
        if not ready:
            outcome['class'] = 'timeout'
            return outcome
        line = stdout.readline()
        if not line.strip():
            outcome['class'] = 'early_exit'
            outcome['exit'] = proc.wait(timeout=2)
            return outcome
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            outcome['class'] = 'invalid_handshake'
            return outcome
        if 'result' not in message:
            outcome['class'] = 'invalid_handshake'
            return outcome
        stdin.write(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) + '\n')
        stdin.flush()
        outcome = {'class': 'handshake', 'exit': None,
                   'server': (message.get('result') or {}).get('serverInfo', {}).get('name')}
        return outcome
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            proc.wait(timeout=2)
        for stream in (stdin, stdout, stderr):
            with contextlib.suppress(Exception):
                stream.close()


def repair(state=None, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Verify the running venv, then atomically re-point the launcher target."""
    path = state_path(state)
    current = read_state(path)
    prefix = venv_prefix()
    target = preflight(prefix)
    viability(target['entry'], prefix, timeout)
    scratch = Path(tempfile.mkdtemp(prefix='palimpsest-repair-'))
    try:
        outcome = handshake(target['entry'], scratch / 'probe.sqlite3', timeout)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if outcome['class'] != 'handshake':
        detail = f"exit {outcome['exit']}" if outcome.get('exit') is not None else outcome['class']
        raise LauncherError(f'candidate failed the MCP handshake ({outcome["class"]}, {detail})')
    state_record = write_state(path, target, expected_generation=current['generation'])
    return {'ok': True, 'state': str(path), 'generation': state_record['generation'],
            'target': target}
