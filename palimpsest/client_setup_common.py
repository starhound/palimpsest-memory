"""Host-neutral configuration policy shared by the coding-client adapters.

The per-host modules under ``integrations/<host>/config.py`` describe only
their own configuration path and entry shape. Everything that must stay
identical across hosts — JSONC preservation, ownership receipts, atomic
writes, the stdio command, and the bounded MCP probe — lives here exactly
once.

Import direction is one-way: this module never imports a host adapter or the
``palimpsest.client_setup`` facade, so adapters can be imported on their own.
"""
import json, os, re, shutil, sys, tempfile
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


def command(db=None, namespace='cloud-hermes/default', workspace='global'):
    adapter = Path(__file__).resolve().parents[1] / 'adapters' / 'palimpsest_mcp.py'
    return [sys.executable, str(adapter), '--db', str(db or Path.home() / '.local/share/palimpsest/memory.sqlite3'), '--namespace', namespace, '--workspace', workspace]


def _backup(path):
    backup = path.with_name(path.name + '.palimpsest-backup')
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup); os.chmod(backup, 0o600)
    return backup


def _receipt(path):
    return path.with_name(path.name + '.palimpsest-install.json')


def install_json(client, parent, path, make_entry, db=None, namespace='cloud-hermes/default', workspace='global'):
    """Install a managed stdio entry while preserving JSONC comments and order."""
    path = Path(path)
    if path.is_symlink(): raise ValueError('refuse symlink config')
    old = path.read_text() if path.exists() else '{}\n'
    cmd = command(db, namespace, workspace); receipt = _receipt(path)
    data, _ = objects(old)
    entry = make_entry(cmd)
    existing = data.get(parent, {}).get('palimpsest') if isinstance(data.get(parent, {}), dict) else None
    if existing is not None:
        if existing == entry and receipt.exists(): return path
        raise ValueError('existing Palimpsest entry differs or is not managed')
    new = edit_json(old, parent, entry); objects(new); owned = entry
    _backup(path)
    atomic(receipt, json.dumps({'version': 1, 'client': client, 'owned': owned, 'created_map': parent not in data}) + '\n')
    atomic(path, new); return path


def uninstall_json(client, parent, path):
    """Remove only the receipt-owned entry, including an empty map we created."""
    path = Path(path); receipt = _receipt(path)
    if not receipt.exists(): raise ValueError('no managed installation receipt')
    record = json.loads(receipt.read_text()); text = path.read_text()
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