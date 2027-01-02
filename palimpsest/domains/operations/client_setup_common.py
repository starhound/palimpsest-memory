"""Host-neutral configuration policy shared by the coding-client adapters.

The per-host modules under ``integrations/<host>/config.py`` describe only
their own configuration path and entry shape. Everything that must stay
identical across hosts — JSONC preservation, ownership receipts, atomic
writes, the stdio command, and the bounded MCP probe — lives here exactly
once.

Import direction is one-way: this module never imports a host adapter or the
``palimpsest.client_setup`` facade, so adapters can be imported on their own.
"""
import json, os, re, shlex, shutil, stat, sys, tempfile
from pathlib import Path

BEGIN = '# BEGIN PALIMPSEST MANAGED\n'
END = '# END PALIMPSEST MANAGED\n'


def mask_jsonc(text):
    # Preserve character offsets, quoted URLs and escapes while masking comments.
    chars = list(text); i = 0; quoted = False
    while i < len(text):
        if quoted:
            if text[i] == '\\': i += 2; continue
            if text[i] == '"': quoted = False
        elif text[i] == '"': quoted = True
        elif text[i:i + 2] in ('//', '/*'):
            end = text.find('\n', i) if text[i:i + 2] == '//' else text.find('*/', i + 2)
            if end < 0: end = len(text) if text[i:i + 2] == '//' else -1
            if end < 0: raise ValueError('unterminated config comment')
            if text[i:i + 2] == '/*': end += 2
            for j in range(i, end):
                if chars[j] not in '\r\n': chars[j] = ' '
            i = end; continue
        i += 1
    if quoted: raise ValueError('unterminated config string')
    masked = ''.join(chars)
    return re.sub(r',(?=\s*[}\]])', ' ', masked)


def objects(text):
    masked = mask_jsonc(text); data = json.loads(masked)
    if not isinstance(data, dict): raise ValueError('config root must be object')

    # Duplicate keys are unsafe: refuse rather than guess which client selects.
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out: raise ValueError('duplicate config key')
            out[k] = v
        return out
    json.loads(masked, object_pairs_hook=pairs)
    return data, masked


def spans(masked, start=0):
    decoder = json.JSONDecoder(); i = masked.index('{', start) + 1; out = {}
    while True:
        while i < len(masked) and masked[i].isspace(): i += 1
        if masked[i] == '}': return out, i
        key, i = decoder.raw_decode(masked, i)
        while masked[i].isspace(): i += 1
        if masked[i] != ':': raise ValueError('invalid config object')
        i += 1
        while masked[i].isspace(): i += 1
        begin = i; _, i = decoder.raw_decode(masked, i); out[key] = (begin, i)
        while masked[i].isspace(): i += 1
        if masked[i] == ',': i += 1
        elif masked[i] != '}': raise ValueError('invalid config object')


def edit_json(text, parent, entry):
    data, masked = objects(text); outer, closing = spans(masked)
    if parent not in data:
        if entry is None: return text
        pos = closing; prefix = ',' if data else ''
        return text[:pos] + prefix + '\n' + json.dumps(parent) + ': ' + json.dumps({'palimpsest': entry}) + '\n' + text[pos:]
    if not isinstance(data[parent], dict): raise ValueError('server map must be object')
    a, _ = outer[parent]; inner, closing = spans(masked, a)
    if 'palimpsest' not in inner:
        if entry is None: return text
        prefix = ',' if data[parent] else ''
        # JSONC trailing comma already exists; do not introduce another.
        j = closing - 1
        while j >= a and (text[j].isspace() or masked[j] == ' '): j -= 1
        if text[a:closing].rstrip().endswith(','): prefix = ''
        # Use masked offsets to find a comma that was replaced as trailing punctuation.
        between = text[max(a + 1, max((v[1] for v in inner.values()), default=a + 1)):closing]
        if re.search(r',', mask_jsonc(between).replace(' ', '')): prefix = ''
        return text[:closing] + prefix + '\n"palimpsest": ' + json.dumps(entry) + '\n' + text[closing:]
    begin, end = inner['palimpsest']
    if entry is not None: return text[:begin] + json.dumps(entry) + text[end:]
    # Remove whole property and adjacent separator; all unrelated content remains.
    keypos = masked.rfind('"palimpsest"', a, begin); after = end
    while masked[after].isspace(): after += 1
    if masked[after] == ',': end = after + 1
    else:
        before = keypos - 1
        while masked[before].isspace(): before -= 1
        if masked[before] == ',': keypos = before
    return text[:keypos] + text[end:]


def atomic(path, text):
    path = Path(path)
    if path.is_symlink(): raise ValueError('refuse symlink configuration')
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, name = tempfile.mkstemp(prefix='.palimpsest-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f: f.write(text); f.flush(); os.fsync(f.fileno())
        os.chmod(name, mode); os.replace(name, path)
    finally:
        if os.path.exists(name): os.unlink(name)


LAUNCHER_STATE_ENV = 'PALIMPSEST_MCP_LAUNCHER_STATE'
LAUNCHER_MARKER = 'Palimpsest managed MCP launcher state'
LAUNCHER_SCHEMA = 1
LAUNCH_MODULE = 'adapters.palimpsest_mcp'
LAUNCH_FLAGS = ('-I', '-X', 'utf8')
LAUNCH_EXEC = 'exec "$target" ' + ' '.join(LAUNCH_FLAGS) + f' -m {LAUNCH_MODULE} "$@"'
DEFAULT_NAMESPACE = 'cloud-hermes/default'
DEFAULT_WORKSPACE = 'global'
DEFAULT_DB = Path.home() / '.local/share/palimpsest/memory.sqlite3'
LAUNCHER_FAILURE_STATUS = 78
PROBE_NAMESPACE = 'palimpsest-setup-probe'
PROBE_WORKSPACE = 'probe'


def launcher_state():
    """Absolute path of the owner-managed launcher state for this user.

    Pinned default: ``$XDG_STATE_HOME/palimpsest/mcp-stdio`` (falling back to
    ``~/.local/state/palimpsest/mcp-stdio``), overridable only with an
    absolute ``PALIMPSEST_MCP_LAUNCHER_STATE``.
    """
    override = os.environ.get(LAUNCHER_STATE_ENV)
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise ValueError(LAUNCHER_STATE_ENV + ' must be an absolute path')
        return path
    base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local/state')
    return Path(base) / 'palimpsest' / 'mcp-stdio'


def target():
    """Absolute runtime argv this installation would start.

    Client configuration never records this. It records only the stable
    launcher state path, so relocating an interpreter or checkout is a
    ``repair`` of that one file instead of a rewrite of every client config.
    ``sys.executable`` is kept unresolved on purpose: a virtual environment is
    only usable through its own ``bin`` path.
    """
    executable = Path(os.path.abspath(sys.executable))
    return [str(executable)]


def runtime_environment():
    """Environment a client would launch the runtime with: no PATH lookup games."""
    keep = ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR')
    return {key: os.environ[key] for key in keep if key in os.environ}


def _check_target(argv):
    if os.name != 'posix':
        raise ValueError('managed launcher state requires a POSIX host')
    if not isinstance(argv, list) or len(argv) != 1:
        raise ValueError('launcher target must be one absolute interpreter path')
    for part in argv:
        if (not isinstance(part, str) or not os.path.isabs(part)
                or any(c in part for c in "'\n\r\x00")):
            raise ValueError('launcher target must be a simple absolute path')
    return argv


def _double_quoted(value):
    """Escape a string for use inside a generated double-quoted shell string."""
    for character in ('\\', '"', '$', '`'):
        value = value.replace(character, '\\' + character)
    return value


def launcher_text(argv, generation=1, state=None):
    """Render the launcher state. Per launch it validates its own state only."""
    _check_target(argv)
    repair = _double_quoted('palimpsest repair --state ' + shlex.quote(str(state))
                            if state is not None else 'palimpsest repair --state <path>')
    header = (f'#!/bin/sh\n# {LAUNCHER_MARKER} v{LAUNCHER_SCHEMA}\n'
              f'# schema: {LAUNCHER_SCHEMA}\n# generation: {int(generation)}\n')
    check = (f'target=\'{argv[0]}\'\n'
             f'if [ ! -x "$target" ]; then\n'
             f'  printf \'%s\\n\' "palimpsest MCP launcher: target $target is missing or '
             f'not executable; re-run: {repair}" >&2\n'
             f'  exit {LAUNCHER_FAILURE_STATUS}\n'
             f'fi\n')
    return header + check + LAUNCH_EXEC + '\n'


def state_generation(raw):
    """Declared generation of a launcher state, or ``None`` if absent."""
    if not isinstance(raw, bytes): return None
    for line in raw[:512].decode('utf-8', 'replace').splitlines()[:6]:
        if line.startswith('# generation: '):
            try: return int(line.split(':', 1)[1].strip())
            except ValueError: return None
    return None


def state_schema(raw):
    """Declared schema version of a launcher state, or ``None`` if not ours."""
    if not isinstance(raw, bytes): return None
    for line in raw[:512].decode('utf-8', 'replace').splitlines()[:4]:
        if line.startswith('# schema: '):
            try: return int(line.split(':', 1)[1].strip())
            except ValueError: return None
    return None


def read_state(state):
    """Bounded read of a launcher state, refusing unsupported schemas."""
    try:
        with open(state, 'rb') as stream: raw = stream.read(8192)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError('launcher state is unreadable') from None
    schema = state_schema(raw)
    if schema is None:
        raise ValueError('launcher state is not owned by this tool; refusing to replace it')
    if schema != LAUNCHER_SCHEMA:
        raise ValueError(f'unsupported launcher state schema {schema}; '
                         f'this tool writes schema {LAUNCHER_SCHEMA}')
    validate_shim(raw, state=state)
    return raw.decode('utf-8')


def _state_directory(directory):
    """Create the state directory at 0700, or validate an existing one as-is.

    An existing directory is never chmod-ed: the caller may have chosen those
    permissions, and rewriting them is a surprise side effect of a lock.
    """
    if not directory.exists():
        missing = []
        current = directory
        while not current.exists():
            missing.append(current)
            current = current.parent
        for created in reversed(missing):
            created.mkdir()
            os.chmod(created, 0o700)
        return
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError('launcher state parent is not a directory')
    if info.st_uid != os.getuid():
        raise ValueError('launcher state directory is not owned by this user')
    if info.st_mode & 0o022:
        raise ValueError('launcher state directory is group- or world-writable; '
                         'refusing to record a launcher there')


def _lock(state, timeout=30.0):
    """Serialize retarget, rollback and probe-compare on one launcher state."""
    import contextlib
    import fcntl
    import time

    @contextlib.contextmanager
    def held():
        _state_directory(state.parent)
        try:
            handle = os.open(str(state) + '.lock',
                             os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise ValueError(f'launcher lock file {state}.lock is not a regular file '
                             f'this user may write') from None
        try:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError(f'launcher lock file {state}.lock is not a regular file '
                                 f'owned by this user')
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ValueError('another launcher retarget is in progress; retry later') from None
                    time.sleep(0.05)
            yield
        finally:
            try: fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError: pass
            os.close(handle)
    return held()


def _replace(state, text, mode=0o755):
    fd, name = tempfile.mkstemp(prefix='.palimpsest-launcher-', dir=state.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(text); stream.flush(); os.fsync(stream.fileno())
        os.chmod(name, mode); os.replace(name, state)
        directory = os.open(state.parent, os.O_RDONLY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(name): os.unlink(name)


def snapshot_state(state):
    """Bytes of a launcher state, or ``None`` when it does not exist yet."""
    try: return Path(state).read_bytes()
    except FileNotFoundError: return None


def write_launcher(state=None, argv=None, expect=None, probe=False, timeout=15,
                   expect_generation=None, *, client_guard=None):
    """Create or retarget the launcher state atomically; never touches clients.

    With ``probe`` the candidate runtime must complete a bounded MCP handshake
    on disposable storage before anything is written. The compare-and-replace
    happens under a lock against the bytes read before the probe, so a slow
    probe cannot overwrite a target installed by another process meanwhile.
    """
    state = Path(state or launcher_state())
    if not state.is_absolute(): raise ValueError('launcher state path must be absolute')
    if state.is_symlink(): raise ValueError('refuse symlink launcher state')
    argv = _check_target(argv or target())
    if state.exists() and not state.is_file():
        raise ValueError('refuse non-regular launcher state')
    snapshot = snapshot_state(state)
    current = read_state(state) if snapshot is not None else None
    previous_generation = state_generation(snapshot) if snapshot is not None else None
    if expect_generation is not None and previous_generation != expect_generation:
        raise ValueError('launcher state generation changed during verification; '
                         'inspect it and retry the repair')
    text = launcher_text(argv, generation=(previous_generation or 0) + 1, state=state)
    if expect is not None and snapshot != expect:
        raise ValueError('launcher state changed during verification; '
                         'inspect it and retry the repair')
    if current is not None:
        # A re-run that would record the same target is a verification, not a
        # change: do not churn the generation or the rollback copy.
        recorded = state_generation(snapshot) if snapshot is not None else None
        if recorded is not None and launcher_text(argv, generation=recorded,
                                                   state=state) == current:
            return {'state': str(state), 'target': argv, 'rewritten': False, 'probe': None,
                    'rollback_available':
                        state.with_name(state.name + '.previous').exists()}
    if current == text:
        return {'state': str(state), 'target': argv, 'rewritten': False, 'probe': None,
                'rollback_available': state.with_name(state.name + '.previous').exists()}
    probe_report = None
    if probe:
        probe_report = probe_runtime(argv, timeout)
        if not probe_report.get('ok'):
            raise ValueError(f'candidate MCP runtime failed ({probe_report["reason"]}); '
                             f'launcher state and configuration left unchanged')
    with _lock(state):
        if expect is not None and snapshot_state(state) != expect:
            raise ValueError('launcher state changed during verification; '
                             'inspect it and retry the repair')
        if snapshot_state(state) != snapshot:
            raise ValueError('launcher state changed during verification; '
                             'inspect it and retry the repair')
        if client_guard is not None:
            client_guard()
        if current is not None:
            _replace(state.with_name(state.name + '.previous'), current, 0o600)
        _replace(state, text)
    return {'state': str(state), 'target': argv, 'rewritten': True, 'probe': probe_report,
            'rollback_available': state.with_name(state.name + '.previous').exists()}


_SHIM_TEMPLATE_ARGV = ['/nonexistent/placeholder/python']


def validate_shim(raw, state=None):
    """Validate a generated launcher script in full and return its target.

    A header check is not enough: anything appended after the generated lines is
    still executable, and a previous state is reactivated verbatim on rollback.
    """
    if not isinstance(raw, bytes):
        raise ValueError('launcher state must be bytes')
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('launcher state is not valid UTF-8') from None
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines.pop()
    expected = launcher_text(_SHIM_TEMPLATE_ARGV, generation=0, state=state).split('\n')
    if expected and expected[-1] == '':
        expected.pop()
    if len(lines) != len(expected):
        raise ValueError('launcher state is not exactly one generated shim')
    target = None
    for index, (found, want) in enumerate(zip(lines, expected)):
        if want.startswith("target='"):
            if not (found.startswith("target='") and found.endswith("'")) or len(found) < len("target=''"):
                raise ValueError('launcher state has no single quoted target line')
            target = found[len("target='"):-1]
            _check_target([target])
            continue
        if want.startswith('# generation: '):
            if not found.startswith('# generation: '):
                raise ValueError('launcher state has no generation line')
            continue
        if found != want:
            raise ValueError(f'launcher state line {index + 1} is not what this installer generates')
    if target is None:
        raise ValueError('launcher state has no target')
    return target


def rollback_launcher(state=None, verify=None):
    """Revalidate the previous shim, then write it forward as a fresh generation."""
    state = Path(state or launcher_state())
    if not state.is_absolute(): raise ValueError('launcher state path must be absolute')
    previous = state.with_name(state.name + '.previous')
    if not previous.is_file() or previous.is_symlink():
        raise ValueError('no previous launcher state to roll back to')
    if state.is_symlink():
        raise ValueError('refuse symlink launcher state')
    expect = snapshot_state(state)
    prior = previous.read_bytes()
    target = validate_shim(prior, state=state)

    def unchanged():
        if (state.is_symlink() or previous.is_symlink() or not previous.is_file()
                or snapshot_state(state) != expect or snapshot_state(previous) != prior):
            raise ValueError('launcher state changed during verification; inspect it and retry')

    argv = [target]
    if verify is not None:
        verify(argv)
    # Cover no-op rollbacks too; repeat under the launcher lock before replacement.
    unchanged()
    result = write_launcher(state, argv=argv, expect=expect, client_guard=unchanged)
    return {'state': str(state), 'rolled_back': True, 'target': argv[0],
            'generation': state_generation(state.read_bytes()),
            'rewritten': result['rewritten']}


def _target_of(text):
    values = []
    for line in text.splitlines():
        if line.startswith(('target=', 'module=')):
            values.append(line.split('=', 1)[1].strip("'"))
    return values


def state_target(text):
    """Absolute target paths declared by a launcher state."""
    return _target_of(text)


def _interpreter(argv):
    """Absolute interpreter for a candidate target, or ``None`` if unknown."""
    if len(argv) == 2:
        return argv[0] if os.path.isabs(argv[0]) else None
    try:
        with open(argv[0], 'rb') as stream:
            first = stream.readline(256)
    except OSError:
        return None
    if not first.startswith(b'#!'):
        # The launcher records the venv interpreter itself, not a wrapper script.
        return argv[0]
    parts = first[2:].decode('utf-8', 'replace').split()
    if not parts:
        return None
    executable = parts[1] if parts[0].endswith('env') and len(parts) > 1 else parts[0]
    return executable if os.path.isabs(executable) else None


_MCP_CHECK = (
    'import importlib.metadata as metadata\n'
    'try:\n'
    '    print(metadata.version("mcp"))\n'
    'except metadata.PackageNotFoundError:\n'
    '    raise SystemExit(3)\n'
)


def _version_tuple(text):
    parts = []
    for piece in str(text).strip().split('.')[:3]:
        digits = ''
        for character in piece:
            if not character.isdigit(): break
            digits += character
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def _mcp_dependency(argv, timeout):
    """The candidate interpreter's own installed MCP SDK, checked against our pin."""
    interpreter = _interpreter(argv)
    if interpreter is None:
        return 'runtime_unavailable', None
    import subprocess
    try:
        result = subprocess.run([interpreter, '-c', _MCP_CHECK], capture_output=True,
                                text=True, timeout=min(max(1.0, float(timeout)), 30),
                                env=runtime_environment(), check=False)
    except (OSError, subprocess.SubprocessError):
        return 'runtime_unavailable', None
    if result.returncode == 3:
        return 'mcp_dependency_missing', None
    if result.returncode != 0:
        return 'runtime_unavailable', None
    version = result.stdout.strip()
    if not version or len(version) > 64:
        return 'runtime_unavailable', None
    parsed = _version_tuple(version)
    if not (1, 12) <= parsed < (2,):
        return 'unsupported_mcp_dependency', version
    return None, version


def _handshake(argv, timeout):
    """Bounded MCP initialize plus initialized notification; sanitized reasons."""
    import queue
    import signal
    import subprocess
    import threading
    import time
    deadline = time.monotonic() + min(max(1.0, float(timeout)), 60)
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True,
                                start_new_session=True, bufsize=1,
                                env=runtime_environment())
    except OSError:
        return 'runtime_unavailable', False
    stdin, stdout = proc.stdin, proc.stdout
    if stdin is None or stdout is None:
        try: proc.kill()
        finally: pass
        return 'runtime_unavailable', False
    responses = queue.Queue()
    try:
        def read():
            for line in stdout:
                if len(line) > 2_000_000: continue
                try: responses.put(json.loads(line))
                except json.JSONDecodeError: continue
            responses.put(None)
        threading.Thread(target=read, daemon=True).start()

        def send(payload):
            stdin.write(json.dumps(payload) + '\n'); stdin.flush()

        def request(ident, method, params):
            send({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params})
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0: return 'handshake_timeout', {}
                try: result = responses.get(timeout=remaining)
                except queue.Empty: return 'handshake_timeout', {}
                if result is None: return 'runtime_exited', {}
                if result.get('id') != ident: continue
                if 'error' in result or not isinstance(result.get('result'), dict):
                    return 'invalid_handshake', {}
                return None, result['result']
        reason, initialized = request(1, 'initialize', {
            'protocolVersion': '2024-11-05', 'capabilities': {},
            'clientInfo': {'name': 'palimpsest-setup', 'version': '1'}})
        if reason: return reason, False
        if not isinstance(initialized.get('serverInfo'), dict):
            return 'invalid_handshake', False
        send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        if proc.poll() is not None: return 'runtime_exited', False
        return None, True
    except (OSError, ValueError, BrokenPipeError):
        return 'invalid_handshake', False
    finally:
        try: os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError): pass
        try: proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            try: os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError): pass
            proc.wait()
        for stream in (stdin, stdout):
            try: stream.close()
            except (OSError, ValueError): pass


def probe_runtime(argv=None, timeout=15):
    """Prove a candidate runtime speaks MCP, against a disposable database.

    Uses the same executable and entry point the launcher will exec, with a
    temporary database and probe scope so startup cannot write to the
    operator's store. A working interpreter or ``--version`` proves nothing:
    the candidate's own installed ``mcp`` dependency is checked against this
    source's requirement and then a bounded stdio initialize plus initialized
    notification must complete. Failures are returned as fixed reasons; the
    candidate's stderr is never captured or forwarded.
    """
    argv = _check_target(argv or target())
    reason, version = _mcp_dependency(argv, timeout)
    report = {'ok': False, 'reason': reason or 'ready', 'mcp_version': version,
              'initialize_ok': False}
    if reason:
        return report
    with tempfile.TemporaryDirectory(prefix='palimpsest-runtime-probe-') as temporary:
        db = Path(temporary) / 'probe.sqlite3'
        command = [argv[0], *LAUNCH_FLAGS, '-m', LAUNCH_MODULE,
                   '--db', str(db), '--namespace', PROBE_NAMESPACE,
                   '--workspace', PROBE_WORKSPACE]
        reason, initialized = _handshake(command, timeout)
        report['database_created'] = db.exists()
    if reason:
        report['reason'] = reason
        return report
    report.update(ok=True, reason='ready', initialize_ok=initialized)
    return report


def launcher_command(state=None):
    return [str(state or launcher_state())]


def command(db=None, namespace=DEFAULT_NAMESPACE, workspace=DEFAULT_WORKSPACE,
            state=None):
    """Managed client argv: stable launcher state, then the operator's flags."""
    return [*launcher_command(state), '--db', str(db or DEFAULT_DB),
            '--namespace', namespace, '--workspace', workspace]


# Legacy argv shapes the installer has written. Only the prefix is replaced;
# the flags after it (database, scope) belong to the operator and are kept.
_PYTHON_MODULE = ('-m', 'adapters.palimpsest_mcp')


def _is_state_argv(value):
    if not os.path.isabs(value) or not os.path.isfile(value): return False
    try:
        if os.path.getsize(value) > 8192: return False
        with open(value, 'rb') as stream: return LAUNCHER_MARKER.encode() in stream.read(8192)
    except OSError:
        return False


def split_launcher(argv, state=None):
    """Return ``(consumed, tail)`` for a managed argv, or ``None`` if unknown."""
    if not isinstance(argv, list) or not argv or not all(isinstance(v, str) and v for v in argv):
        return None
    if state is not None and argv[0] == str(state):
        return 1, argv[1:]
    if _is_state_argv(argv[0]):
        return 1, argv[1:]
    if len(argv) >= 3 and argv[1:3] == list(_PYTHON_MODULE):
        return 3, argv[3:]
    if len(argv) >= 2 and Path(argv[1]).name == 'palimpsest_mcp.py':
        return 2, argv[2:]
    if Path(argv[0]).name == 'palimpsest-mcp':
        return 1, argv[1:]
    return None


def _backup(path):
    backup = path.with_name(path.name + '.palimpsest-backup')
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup); os.chmod(backup, 0o600)
    return backup


def _receipt(path):
    return path.with_name(path.name + '.palimpsest-install.json')


def _client_guard(path):
    """Detect config or receipt edits across a slow probe, not a multi-file lock."""
    def snapshot():
        files = (path, _receipt(path))
        if any(item.is_symlink() or (item.exists() and not item.is_file()) for item in files):
            raise ValueError('refuse non-regular client configuration or receipt')
        return tuple(snapshot_state(item) for item in files)

    before = snapshot()

    def verify():
        if snapshot() != before:
            raise ValueError('client configuration or receipt changed during verification; '
                             'inspect it and retry')

    return verify


def install_json(client, parent, path, make_entry, command_from_entry, db=None,
                 namespace=DEFAULT_NAMESPACE, workspace=DEFAULT_WORKSPACE, probe=False,
                 timeout=15, state=None):
    """Install a managed stdio entry while preserving JSONC comments and order."""
    path = Path(path)
    if path.is_symlink(): raise ValueError('refuse symlink config')
    state = Path(state or launcher_state())
    verify = _client_guard(path)
    old = path.read_text() if path.exists() else '{}\n'
    cmd = command(db, namespace, workspace, state); receipt = _receipt(path)
    data, _ = objects(old)
    entry = make_entry(cmd)
    existing = data.get(parent, {}).get('palimpsest') if isinstance(data.get(parent, {}), dict) else None
    if existing is not None:
        # A matching receipt means this tool owns the entry; the launcher may
        # predate the stable absolute form, so repair instead of refusing.
        if receipt.exists():
            _repair_entry(client, parent, path, make_entry, command_from_entry, probe=probe,
                          timeout=timeout, state=state, requested_entry=entry)
            return path
        raise ValueError('existing Palimpsest entry differs or is not managed')
    if receipt.exists():
        prior = json.loads(receipt.read_text())
        if not isinstance(prior, dict) or 'pending' in prior:
            raise ValueError('managed entry missing or pending repair; inspect configuration')
    new = edit_json(old, parent, entry); objects(new); owned = entry
    write_launcher(state, probe=probe, timeout=timeout, client_guard=verify)
    verify()
    _backup(path)
    atomic(receipt, json.dumps({'version': 1, 'client': client, 'owned': owned, 'created_map': parent not in data}) + '\n')
    atomic(path, new); return path


def _owned_entry(client, parent, path, command_from_entry, *, resume=False):
    """Return the receipt-owned argv and config text, refusing anything else."""
    path = Path(path); receipt = _receipt(path)
    if not receipt.exists(): raise ValueError('no managed installation receipt')
    try:
        record = json.loads(receipt.read_text())
    except (OSError, json.JSONDecodeError):
        raise ValueError('managed installation receipt is unreadable') from None
    if not isinstance(record, dict) or record.get('client') != client:
        raise ValueError('client mismatch')
    text = path.read_text()
    data, _ = objects(text)
    servers = data.get(parent)
    entry = servers.get('palimpsest') if isinstance(servers, dict) else None
    if resume and 'pending' in record and entry == record['pending']:
        # Derive the authorized replacement from the original command below,
        # never from the pending command itself.
        entry = record.get('owned')
    if not isinstance(entry, dict) or entry != record.get('owned'):
        raise ValueError('managed entry was changed; refusing to repair or remove')
    argv = command_from_entry(entry)
    if not isinstance(argv, list) or not argv or not all(isinstance(v, str) and v for v in argv):
        raise ValueError('managed entry has an invalid command')
    return record, argv, text


def configured_command(client, parent, path, command_from_entry):
    """Configured argv for this client, or ``None`` when unowned or unreadable."""
    try:
        _, argv, _ = _owned_entry(client, parent, path, command_from_entry)
        return argv
    except (OSError, ValueError, TypeError):
        return None


def repair_json(client, parent, path, make_entry, command_from_entry, probe=True, timeout=15,
                state=None):
    """Re-point a receipt-owned entry at the current stable launcher.

    Only the launcher prefix changes. The caller's database and scope flags,
    every unrelated setting, and the receipt's ownership record are preserved,
    and the candidate command is probed before any file is written.
    """
    path = Path(path)
    if path.is_symlink(): raise ValueError('refuse symlink config')
    return _repair_entry(client, parent, path, make_entry, command_from_entry,
                         probe=probe, timeout=timeout, state=state)


def _repair_entry(client, parent, path, make_entry, command_from_entry, *, probe, timeout,
                  state=None, requested_entry=None):
    verify = _client_guard(path)
    record, argv, text = _owned_entry(client, parent, path, command_from_entry, resume=True)
    state = Path(state or launcher_state())
    split = split_launcher(argv, state)
    if split is None:
        raise ValueError('unrecognized managed launcher; uninstall and install again')
    _, tail = split
    wanted = command_from_entry(make_entry([*launcher_command(state), *tail]))
    new_entry = make_entry(wanted)
    if requested_entry is not None and requested_entry != new_entry:
        raise ValueError('requested database or scope differs from managed command; '
                         'retry with the original arguments')
    if 'pending' in record and (record['pending'] != new_entry or wanted == argv):
        raise ValueError('pending repair target changed; retry with the original launcher')
    report = {'path': str(path), 'client': client, 'launcher_state': str(state),
              'command': wanted, 'previous_command': argv, 'repaired': wanted != argv}
    # The launcher is retargeted (or created) before any client config is
    # rewritten, and the candidate runtime is probed first when requested.
    report['launcher'] = write_launcher(state, probe=probe, timeout=timeout, client_guard=verify)
    verify()
    if not report['repaired']:
        return report
    receipt = _receipt(path)
    updated = {'version': record.get('version', 1), 'client': client, 'owned': new_entry,
               'created_map': record.get('created_map', parent in objects(text)[0])}
    _backup(path)
    pending = dict(record, pending=new_entry)
    if 'pending' not in record:
        atomic(receipt, json.dumps(pending) + '\n')

    def check_pending():
        if receipt.is_symlink() or json.loads(receipt.read_text()) != pending:
            raise ValueError('client receipt changed during repair')

    if objects(text)[0][parent]['palimpsest'] != new_entry:
        # Do not overwrite an edit that arrived while the intent was persisted.
        if path.is_symlink() or path.read_text() != text:
            raise ValueError('client configuration changed during repair')
        check_pending()
        atomic(path, edit_json(text, parent, new_entry))
    check_pending()
    servers = None if path.is_symlink() else objects(path.read_text())[0].get(parent)
    if not isinstance(servers, dict) or servers.get('palimpsest') != new_entry:
        raise ValueError('client configuration changed during repair')
    atomic(receipt, json.dumps(updated) + '\n')
    return report


def uninstall_json(client, parent, path, command_from_entry=None):
    """Remove only the receipt-owned entry, including an empty map we created."""
    path = Path(path); receipt = _receipt(path)
    if not receipt.exists(): raise ValueError('no managed installation receipt')
    try:
        record = json.loads(receipt.read_text()); text = path.read_text()
    except (OSError, json.JSONDecodeError):
        raise ValueError('managed installation receipt is unreadable') from None
    if record['client'] != client: raise ValueError('client mismatch')
    data, _ = objects(text)
    if data.get(parent, {}).get('palimpsest') != record['owned']:
        raise ValueError('managed entry was changed; refusing removal')
    new = edit_json(text, parent, None); parsed, _ = objects(new)
    if parsed.get(parent) == {} and record.get('created_map'):
        _, masked = objects(new); outer, _ = spans(masked); begin, end = outer[parent]
        start = masked.rfind(json.dumps(parent), 0, begin); after = end
        while masked[after].isspace(): after += 1
        if masked[after] == ',': end = after + 1
        else:
            before = start - 1
            while masked[before].isspace(): before -= 1
            if masked[before] == ',': start = before
        new = new[:start] + new[end:]
        objects(new)
    atomic(path, new); receipt.unlink(); return path


def diagnose_json(client, parent, path, command_from_entry, probe=False, timeout=15):
    path = Path(path)
    try:
        text = path.read_text()
        data, _ = objects(text); entry = data.get(parent, {}).get('palimpsest')
        if not isinstance(entry, dict): raise ValueError('entry missing')
        cmd = command_from_entry(entry)
        if not isinstance(cmd, list) or not cmd or not all(isinstance(v, str) for v in cmd): raise ValueError('invalid command')
        report = {'ok': True, 'client': client, 'configured': True, 'probe_performed': False, 'client_executable_available': shutil.which(client) is not None}
        if probe:
            result = probe_mcp(cmd, timeout); report.update(result); report['probe_performed'] = True
        return report
    except (OSError, ValueError, TypeError):
        return {'ok': False, 'client': client, 'configured': False, 'error': 'configuration missing or invalid; no values exposed'}


def probe_mcp(cmd, timeout=15):
    """Opt-in process execution: actual initialize/list/health, no arbitrary write tool."""
    import subprocess, threading, queue, time
    timeout = max(1, min(float(timeout), 60)); deadline = time.monotonic() + timeout
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        responses = queue.Queue()

        def read():
            for line in proc.stdout:
                if len(line) > 2_000_000: continue
                try: responses.put(json.loads(line))
                except json.JSONDecodeError: continue
        thread = threading.Thread(target=read, daemon=True); thread.start()

        def send(payload):
            proc.stdin.write(json.dumps(payload) + '\n'); proc.stdin.flush()

        def request(n, method, params):
            send({'jsonrpc': '2.0', 'id': n, 'method': method, 'params': params})
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0: raise TimeoutError()
                result = responses.get(timeout=remaining)
                if result.get('id') == n:
                    if 'error' in result: raise ValueError('MCP returned error')
                    return result.get('result', {})
        init = request(1, 'initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'palimpsest-doctor', 'version': '1'}})
        send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        tools = request(2, 'tools/list', {}); names = sorted(t['name'] for t in tools.get('tools', []))
        health = request(3, 'tools/call', {'name': 'memory_health', 'arguments': {}})
        ok = not health.get('isError', False) and 'code_task_context' in names
        return {'ok': ok, 'initialize_ok': bool(init.get('serverInfo')), 'tool_names': names, 'health_ok': not health.get('isError', False)}
    except (OSError, ValueError, TimeoutError, queue.Empty, BrokenPipeError):
        return {'ok': False, 'error': 'MCP launch, protocol, or timeout failure; inspect local client logs (diagnostic payload withheld)'}
    finally:
        if proc:
            import signal
            try: os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError: pass
            try: proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try: os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                proc.wait()
            proc.stdin.close(); proc.stdout.close()