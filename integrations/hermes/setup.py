"""Provision a Palimpsest-owned memory store in a compatible Hermes profile."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from palimpsest.authority_client import AuthorityClient, AuthorityClientError


class HermesSetupError(RuntimeError):
    """An operator-actionable failure that may safely be shown by the setup CLI."""


_RUNTIME_PROBE = """
import importlib.util, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import hermes_bootstrap
from hermes_constants import get_hermes_home
from hermes_cli.config import load_config_readonly
from agent.memory_provider import MemoryProvider
def require(condition, message):
    if not condition:
        raise RuntimeError(message)

require(get_hermes_home().resolve() == Path(sys.argv[2]).resolve(), 'Hermes home mismatch')
memory = load_config_readonly().get('memory', {})
native_store_api = callable(getattr(MemoryProvider, 'create_memory_store', None))
try:
    from plugins.memory import load_memory_provider, find_provider_dir
    plugin_provider_api = callable(load_memory_provider) and callable(find_provider_dir)
except ImportError:
    plugin_provider_api = False
if sys.argv[3] == 'verify':
    require(get_hermes_home().resolve() == Path(sys.argv[2]).resolve(), 'Hermes home mismatch')
    require(memory.get('provider') == 'palimpsest', 'Palimpsest provider not selected')
    if native_store_api:
        from tools.memory_tool import make_memory_store
        require(memory.get('provider_store') is True, 'Hermes provider_store is not enabled')
        store = make_memory_store(hermes_home=sys.argv[2], memory_config=memory)
        require(type(store).__name__ not in ('MemoryStore', 'UnavailableMemoryStore'), 'Hermes memory store is unavailable')
        require(callable(getattr(store, 'allows_unattended_maintenance', None)), 'Hermes store lacks maintenance safety API')
        require(store.allows_unattended_maintenance() is True, 'Hermes store does not permit unattended maintenance')
    else:
        provider = load_memory_provider('palimpsest', register_skills=False)
        require(isinstance(provider, MemoryProvider), 'Hermes provider has wrong type')
        required = ('initialize', 'is_available', 'unavailable_reason', 'system_prompt_block',
                    'prefetch', 'queue_prefetch', 'recall_status', 'sync_turn',
                    'get_tool_schemas', 'handle_tool_call', 'shutdown', 'on_turn_start',
                    'on_session_end', 'on_session_switch', 'on_pre_compress', 'on_delegation',
                    'get_config_schema', 'save_config', 'on_memory_write', 'backup_paths',
                    'read_config_fields', 'write_config_fields')
        require(all(callable(getattr(provider, hook, None)) for hook in required), 'Hermes provider API incomplete')
        require(provider.is_available() or 'authority' in provider.unavailable_reason().lower(), 'Hermes provider unavailable')
        names = {item.get('name') for item in provider.get_tool_schemas()}
        require({'memory_health', 'memory_inspect', 'memory_search_hybrid'} <= names, 'Hermes read-only tools missing')
        require(not ({'memory_remember', 'memory_correct', 'memory_forget'} & names),
            'provider must not expose authority write tools to the model')
print(json.dumps({'provider': memory.get('provider'), 'provider_store': memory.get('provider_store'),
                  'manual_approval': memory.get('write_approval'), 'native_store_api': native_store_api,
                  'plugin_provider_api': plugin_provider_api, 'memory': memory}))
"""

RECEIPT = '.palimpsest-ownership.json'
# The host CLI can serialize behind its own config lock; a 25 s ceiling turned a
# healthy host into "Hermes rejected setup" on a busy profile.
_HOST_TIMEOUT = 120
_BACKUP = '.palimpsest-plugin-backup'
_PYTHON_CACHE_FILE = re.compile(
    r'(?:__init__|cli|authority_client|hermes_authority_store|capture_redaction|relationship_policy|retrieval)'
    r'\.cpython-[0-9]+t?(?:\.opt-[12])?\.pyc\Z'
)
_RECEIPT_OWNER = 'palimpsest'
_RECEIPT_ADAPTER = 'hermes'
_SAFE_NAME = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$')
# Legacy (pre-receipt) install manifests, see _legacy_owned().
_LEGACY_MANIFEST = re.compile(rb'^name:[ \t]*["\']?palimpsest["\']?[ \t]*$', re.M)
_LEGACY_VERSION = re.compile(rb'^version:[ \t]*["\']?([0-9A-Za-z._-]{1,32})["\']?[ \t]*$', re.M)
_DIGEST = re.compile(r'^[0-9a-f]{64}$')
# Dashboard panel and desktop plugin shipped inside the wheel. These exact relative
# paths are the only nested names a receipt may list; they mirror
# scripts/build_hermes_plugin.py UI_SOURCES (the panel manifest is version-stamped).
_UI_FILES = ('dashboard/manifest.json', 'dashboard/plugin_api.py', 'dashboard/dist/library-v4.js',
             'dashboard/dist/library-v3.css', 'desktop/plugin.js')
_UI_COMPONENTS = ('dashboard', 'desktop')
_MAX_FILE = 2_097_152


def _host(executable: str, home: Path, *args: str) -> str:
    env = dict(os.environ, HERMES_HOME=str(home))
    for key in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV', 'HERMES_PROFILE'):
        env.pop(key, None)
    return _run([executable, *args], env, home)


def _run(command: list[str], environment: dict[str, str], cwd: Path) -> str:
    try:
        result = subprocess.run(command, check=True, capture_output=True, timeout=_HOST_TIMEOUT,
                                cwd=cwd, env=environment, text=True)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise HermesSetupError('Hermes rejected setup or validation; check the selected profile and host compatibility.') from None
    return result.stdout


def _probe(executable: str, home: Path, operation: str) -> dict:
    try:
        launch = json.loads(_host(executable, home, '--print-runtime-command'))
        # The official launcher reports a JSON argv vector. Validate its shape
        # and every element we index before building a command from it, so a
        # malformed host cannot raise past the caller's rollback boundary.
        if (not isinstance(launch, list) or len(launch) < 4
                or not all(isinstance(item, str) for item in launch[:4])):
            raise ValueError('unexpected Hermes launcher')
        python = Path(launch[0])
        if not python.is_absolute() or not python.is_file() or launch[1:3] != ['-I', '-c']:
            raise ValueError('unexpected Hermes launcher')
        # Read the literal source path from the host's official launcher, but do
        # not eval any shell/launcher output. Run only the probe code above.
        candidates = []
        for node in ast.walk(ast.parse(launch[3])):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'insert' and ast.unparse(node.func.value) == 'sys.path'
                    and len(node.args) == 2):
                path = ast.literal_eval(node.args[1])
                if isinstance(path, str) and Path(path).is_absolute() and (Path(path) / 'hermes_bootstrap.py').is_file():
                    candidates.append(path)
        if len(candidates) != 1:
            raise ValueError('no unambiguous Hermes runtime path')
        env = dict(os.environ, HERMES_HOME=str(home))
        for key in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV', 'HERMES_PROFILE'):
            env.pop(key, None)
        out = json.loads(_run([str(python), '-I', '-c', _RUNTIME_PROBE, candidates[0], str(home), operation], env, home))
        if not isinstance(out, dict):
            raise ValueError('unexpected result')
        out['native_store_api'] = out.get('native_store_api') is True
        out['plugin_provider_api'] = out.get('plugin_provider_api') is True
        if not out['native_store_api'] and not out['plugin_provider_api']:
            raise HermesSetupError('Hermes lacks both native_store_api and plugin_provider_api capabilities.')
        return out
    except HermesSetupError:
        raise
    except (ValueError, OSError, IndexError, KeyError, TypeError, SyntaxError,
            UnicodeError, subprocess.SubprocessError):
        raise HermesSetupError('Hermes runtime capability probe failed; native_store_api and plugin_provider_api were not confirmed.') from None


def _verify_host(executable: str, home: Path, info: dict | None = None) -> None:
    info = _probe(executable, home, 'preflight') if info is None else info
    provider = info.get('provider')
    if provider not in (None, '', 'default', 'builtin', 'built-in', 'none', 'palimpsest'):
        raise HermesSetupError('Refusing to replace an existing Hermes memory provider.')
    value = info.get('manual_approval')
    if value is True or (isinstance(value, str) and value.strip().lower() in {'on', 'true', 'yes', '1', 'approve', 'enabled'}):
        raise HermesSetupError('Hermes has explicitly enabled memory.write_approval; setup will not override it.')


def _select_provider(executable: str, home: Path, capabilities: dict) -> None:
    _host(executable, home, 'config', 'set', 'memory.provider', 'palimpsest')
    if capabilities.get('native_store_api') is True:
        _host(executable, home, 'config', 'set', 'memory.provider_store', 'true')
    elif isinstance(capabilities.get('memory'), dict) and 'provider_store' in capabilities['memory']:
        _host(executable, home, 'config', 'unset', 'memory.provider_store')


def _verify_activation(executable: str, home: Path) -> None:
    _probe(executable, home, 'verify')


def _private_token(path: Path) -> str:
    try:
        if not path.is_absolute() or path.is_symlink():
            raise ValueError('unsafe path')
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, encoding='ascii') as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077
                    or not 32 <= st.st_size <= 8194):
                raise ValueError('unsafe credential file')
            return stream.read(8195).rstrip('\r\n')
    except (ValueError, OSError):
        raise HermesSetupError('Hermes requires owner-private, absolute read and write authority token files.') from None


def _safe_root(path: Path) -> None:
    if path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o022:
        raise HermesSetupError('Choose an existing Hermes profile directory owned and writable only by its owner.')


@contextmanager
def _install_lock(home: Path):
    lock = home / '.palimpsest-install.lock'
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        raise HermesSetupError('An existing or stale Palimpsest setup lock is present in this profile.') from None
    os.close(fd)
    try:
        yield
    finally:
        lock.unlink()


def _replace_config(target: Path, content: bytes, mode: int) -> None:
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.palimpsest-config-', delete=False) as staged:
        candidate = Path(staged.name)
        try:
            staged.write(content)
            staged.flush()
            os.fsync(staged.fileno())
            staged.close()
            candidate.chmod(mode)
            candidate.replace(target)
        finally:
            candidate.unlink(missing_ok=True)


def _build_version() -> str:
    try:
        return version('palimpsest-memory')
    except PackageNotFoundError:
        # Source development only; packaged versions always have wheel metadata.
        return '0.0.0'


def _asset(assets: Path, *names: str) -> bytes:
    """Read the first present payload asset.

    The installer stages deployed file names (``hermes_authority.py``,
    ``hermes_authority_store.py``); the integration's canonical names are accepted
    too, so a caller can stage the package directory itself without renaming files.
    """
    for name in names:
        path = assets / name
        if path.is_file():
            return path.read_bytes()
    raise HermesSetupError(f'The Hermes payload asset {names[0]} is missing.')


def _panel_manifest(source: bytes, build_version: str) -> bytes:
    """Stamp the panel manifest with this build's version (mirrors build_hermes_plugin)."""
    document = json.loads(source.decode('utf-8'))
    document['version'] = build_version
    return (json.dumps(document, sort_keys=True) + '\n').encode('utf-8')


def _ui_payload(build_version: str) -> dict[str, bytes]:
    root = Path(__file__).with_name('ui')
    payload: dict[str, bytes] = {}
    for name in _UI_FILES:
        path = root / name
        try:
            if path.is_symlink() or not path.is_file():
                raise OSError
            payload[name] = path.read_bytes()
        except OSError:
            raise HermesSetupError(f'The Hermes UI asset {name} is missing from this package.') from None
    payload['dashboard/manifest.json'] = _panel_manifest(payload['dashboard/manifest.json'], build_version)
    return payload


def _payload(assets: Path, settings: dict, build_version: str, ui: bool = True) -> dict[str, bytes]:
    engine = Path(__file__).parents[2] / 'palimpsest'
    return {**(_ui_payload(build_version) if ui else {}), **{
        '__init__.py': _asset(assets, 'hermes_authority.py', 'authority.py'),
        'cli.py': Path(__file__).with_name('cli.py').read_bytes().replace(
            b'_RUNTIME = None  # pinned by the managed installer',
            f'_RUNTIME = {sys.executable!r}'.encode(), 1),
        'hermes_authority_store.py': _asset(assets, 'hermes_authority_store.py',
                                            'authority_store.py'),
        'authority_client.py': _asset(assets, 'authority_client.py'),
        'relationship_policy.py': _asset(engine, 'relationship_policy.py'),
        'retrieval.py': _asset(engine, 'retrieval.py'),
        'capture_redaction.py': _asset(engine, 'redaction.py'),
        'plugin.yaml': f'name: palimpsest\nkind: memory\nversion: {build_version}\ndescription: Palimpsest OpenSearch native memory\n'.encode(),
        'authority.json': (json.dumps(settings, sort_keys=True, indent=2) + '\n').encode(),
    }}


def _ownership_receipt(files: dict[str, bytes], build_version: str) -> bytes:
    """Owner receipt: proves a directory was installed by this installer and is unmodified."""
    document = {
        'schema': 1,
        'owner': _RECEIPT_OWNER,
        'adapter': _RECEIPT_ADAPTER,
        'version': build_version,
        'files': {name: sha256(contents).hexdigest() for name, contents in sorted(files.items())},
    }
    return (json.dumps(document, sort_keys=True, indent=2) + '\n').encode()


def _parse_receipt(data: bytes | None) -> dict | None:
    if data is None:
        return None
    try:
        document = json.loads(data)
    except (ValueError, UnicodeError):
        return None
    if (not isinstance(document, dict) or document.get('schema') != 1
            or document.get('owner') != _RECEIPT_OWNER
            or document.get('adapter') != _RECEIPT_ADAPTER):
        return None
    build_version, files = document.get('version'), document.get('files')
    if not isinstance(build_version, str) or not build_version or len(build_version) > 128:
        return None
    if not isinstance(files, dict) or not files:
        return None
    clean: dict[str, str] = {}
    for name, digest in files.items():
        if not isinstance(name, str) or not isinstance(digest, str) or not _DIGEST.match(digest):
            return None
        # Flat names as before; the only nested names are the exact packaged UI paths.
        if '/' in name:
            if name not in _UI_FILES:
                return None
        elif name in {RECEIPT, '.', '..', *_UI_COMPONENTS} or not _SAFE_NAME.fullmatch(name):
            return None
        clean[name] = digest
    # A managed Hermes plugin always carries these two files.
    if 'plugin.yaml' not in clean or 'authority.json' not in clean:
        return None
    return {'version': build_version, 'files': clean}


def _ordinary_bytecode_cache(path: Path, *, private_parent: bool) -> bool:
    state = path.lstat()
    write_mask = 0 if private_parent else 0o022
    if not stat.S_ISDIR(state.st_mode) or state.st_uid != os.getuid() or state.st_mode & write_mask:
        return False
    for item in path.iterdir():
        child = item.lstat()
        if (not _PYTHON_CACHE_FILE.fullmatch(item.name) or not stat.S_ISREG(child.st_mode)
                or child.st_uid != os.getuid() or child.st_mode & write_mask or child.st_nlink != 1):
            return False
    return True


def _read_nested(target: Path, name: str) -> bytes | None:
    """Read one owned UI file; ``None`` when absent, ``ValueError`` when anything on the way is unsafe."""
    current = target
    parts = name.split('/')
    for part in parts[:-1]:
        current = current / part
        try:
            state = current.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(state.st_mode) or state.st_uid != os.getuid() or state.st_mode & 0o022:
            raise ValueError('unsafe directory')
    path = current / parts[-1]
    try:
        state = path.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(state.st_mode) or state.st_uid != os.getuid() or state.st_mode & 0o022
            or state.st_size > _MAX_FILE or state.st_nlink != 1):
        raise ValueError('unsafe file')
    return path.read_bytes()


def _read_directory(target: Path, nested: tuple[str, ...] | list[str] | set[str] = ()) -> dict[str, bytes] | None:
    """Read the owned payload, excluding only recognized Python-generated bytecode.

    *nested* names exact UI paths below the plugin directory that are part of the
    owned payload; every other nested file is a host extension and is never read.
    """
    if target.is_symlink() or not target.is_dir():
        return None
    entries: dict[str, bytes] = {}
    try:
        root = target.lstat()
        if not stat.S_ISDIR(root.st_mode) or root.st_uid != os.getuid() or root.st_mode & 0o022:
            return None
        private_parent = not root.st_mode & 0o077
        for entry in target.iterdir():
            if entry.name == '__pycache__':
                # Only bytecode this payload could have produced is tolerated; an
                # unknown cache entry is someone else's file, not an extension.
                if entry.is_dir() and _ordinary_bytecode_cache(entry, private_parent=private_parent):
                    continue
                return None
            if entry.is_symlink():
                return None
            # Other directories are host-profile extensions (dashboard panel,
            # desktop assets); they are carried across swaps, never read as ours.
            if entry.is_dir():
                continue
            if not entry.is_file() or entry.stat().st_size > _MAX_FILE:
                return None
            entries[entry.name] = entry.read_bytes()
        for name in sorted(nested):
            if name not in _UI_FILES:
                return None
            data = _read_nested(target, name)
            if data is not None:
                entries[name] = data
    except (OSError, ValueError):
        return None
    return entries


def _managed_entries(target: Path) -> tuple[dict[str, bytes], dict] | None:
    entries = _read_directory(target)
    if entries is None:
        return None
    receipt = _parse_receipt(entries.get(RECEIPT))
    if receipt is None:
        return None
    entries = _read_directory(target, [name for name in receipt['files'] if '/' in name])
    if entries is None or _parse_receipt(entries.get(RECEIPT)) != receipt:
        return None
    content = {name: data for name, data in entries.items() if name != RECEIPT}
    # Extra files stay a refusal: a stray module beside the payload can shadow an
    # import. Extra directories are host extensions and never enter ``entries``.
    if set(receipt['files']) != set(content):
        return None
    if not all(receipt['files'][name] == sha256(data).hexdigest() for name, data in content.items()):
        return None
    return content, receipt


def _legacy_owned(target: Path, home: Path | None) -> dict | None:
    """A pre-receipt (0.14.x) managed install: legacy marker + our own manifest.

    Those releases wrote ``plugins/palimpsest`` through the legacy host path and
    left no ownership receipt, so the receipt check alone would call the
    provider's own directory foreign and refuse every upgrade. The native marker
    is only written by that installer, so requiring it keeps a foreign plugin
    that merely borrows the name unowned.
    """
    if home is None or not (home / 'palimpsest-native.enabled').exists():
        return None
    manifest = target / 'plugin.yaml'
    if target.is_symlink() or not manifest.is_file() or manifest.is_symlink():
        return None
    try:
        data = manifest.read_bytes()
    except OSError:
        return None
    if not _LEGACY_MANIFEST.search(data):
        return None
    match = _LEGACY_VERSION.search(data)
    version = match.group(1).decode('ascii', 'replace') if match else 'legacy'
    return {'version': version, 'files': {}}


def _classify(target: Path, files: dict[str, bytes], home: Path | None = None) -> str:
    """``missing``, ``current`` (exact new payload), ``managed`` (owned older install), or ``unowned``."""
    if not target.exists() and not target.is_symlink():
        return 'missing'
    entries = _read_directory(target, [name for name in files if '/' in name])
    if entries is None:
        return 'managed' if _legacy_owned(target, home) is not None else 'unowned'
    content = {name: data for name, data in entries.items() if name != RECEIPT}
    if set(content) == set(files) and all(content[name] == files[name] for name in files):
        return 'current'
    owned = _managed_entries(target) is not None or _legacy_owned(target, home) is not None
    return 'managed' if owned else 'unowned'


def _receipt_matches(target: Path, receipt: bytes) -> bool:
    entries = _read_directory(target)
    return entries is not None and entries.get(RECEIPT) == receipt


def _carry_extensions(target: Path, staged: Path, skip: set[str]) -> None:
    """Copy host-profile extensions (everything beside our payload) into the swap.

    Files named in *skip* (the new payload, the receipt, and anything the replaced
    install owned) are never carried; regenerable bytecode is dropped. A link is
    refused rather than silently dropped or followed.
    """
    def walk(source: Path, prefix: str) -> None:
        children = sorted(source.iterdir())
        if not children and prefix:
            (staged / prefix).mkdir(mode=0o700, parents=True, exist_ok=True)
        for entry in children:
            relative = prefix + entry.name
            if entry.name == '__pycache__':
                continue
            if entry.is_symlink():
                raise HermesSetupError('Refusing to move a linked file inside the Hermes plugin directory.')
            if entry.is_dir():
                walk(entry, relative + '/')
            elif entry.is_file():
                if relative in skip:
                    continue
                destination = staged / relative
                destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copy2(entry, destination)
            else:
                raise HermesSetupError('Refusing to move a special file inside the Hermes plugin directory.')

    walk(target, '')


def _owned_names(target: Path) -> set[str]:
    managed = _managed_entries(target) if target.is_dir() and not target.is_symlink() else None
    return set(managed[1]['files']) if managed is not None else set()


def _plan_ui(target: Path, files: dict[str, bytes]) -> tuple[dict[str, bytes], dict[str, str]]:
    """Drop each UI component that would overwrite or traverse something we do not own.

    A component (``dashboard``, ``desktop``) is installed whole or not at all. It is
    skipped, and its existing files left alone, when any of its paths already exists
    without being listed in this directory's verified ownership receipt, or when a
    parent is not a plain directory.
    """
    owned = _owned_names(target)
    chosen = {name: data for name, data in files.items() if '/' not in name}
    report: dict[str, str] = {}
    for component in _UI_COMPONENTS:
        names = [name for name in files if name.split('/')[0] == component]
        if not names:
            continue
        reason = ''
        for name in names:
            parts = name.split('/')
            current = target
            for index, part in enumerate(parts):
                current = current / part
                try:
                    state = current.lstat()
                except FileNotFoundError:
                    break
                if index < len(parts) - 1:
                    if not stat.S_ISDIR(state.st_mode):
                        reason = 'an existing parent is not a plain directory'
                        break
                elif name not in owned:
                    reason = 'an existing file is not owned by Palimpsest'
            if reason:
                break
        if reason:
            report[component] = 'preserved: ' + reason
        else:
            chosen.update({name: files[name] for name in names})
            report[component] = 'installed'
    return chosen, report


def _stage_plugin(home: Path, files: dict[str, bytes], receipt: bytes) -> Path:
    staging = Path(tempfile.mkdtemp(prefix='.palimpsest-plugin-', dir=home))
    try:
        staging.chmod(0o700)
        for name, data in files.items():
            path = staging / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o600)
        path = staging / RECEIPT
        path.write_bytes(receipt)
        path.chmod(0o600)
        return staging
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _private_directories(root: Path) -> None:
    for directory in (root, *(path for path in root.rglob('*') if path.is_dir() and not path.is_symlink())):
        directory.chmod(0o700)


def _plugin_backup(home: Path) -> Path:
    return home / _BACKUP


def _recover_backup(home: Path, target: Path) -> None:
    """Finish or undo a swap interrupted between the two renames of a previous run."""
    backup = _plugin_backup(home)
    if backup.is_symlink() or (backup.exists() and not backup.is_dir()):
        raise HermesSetupError('A Palimpsest setup backup is not a directory; inspect this profile before retrying.')
    if not backup.is_dir():
        return
    if _managed_entries(backup) is None:
        raise HermesSetupError('An unrecognized Palimpsest setup backup blocks this profile; inspect it before retrying.')
    if target.exists() or target.is_symlink():
        if _managed_entries(target) is None:
            raise HermesSetupError('An unfinished Palimpsest upgrade left a live plugin and a backup; inspect this profile before retrying.')
        # Do not assume a previous activation succeeded merely because the payload landed.
        _rollback_plugin(home, target, backup)
    else:
        os.replace(backup, target)


def _exchange(staging: Path, target: Path, home: Path) -> Path | None:
    """Move the old plugin aside, then move the staged install in; return the backup path."""
    backup = _plugin_backup(home)
    if backup.exists() or backup.is_symlink():
        raise HermesSetupError('An existing Palimpsest setup backup blocks this profile; inspect it before retrying.')
    existed = target.exists() or target.is_symlink()
    if existed:
        os.replace(target, backup)
    try:
        os.replace(staging, target)
    except BaseException:
        if existed:
            os.replace(backup, target)
        raise
    return backup if existed else None


def _rollback_plugin(home: Path, target: Path, backup: Path | None) -> None:
    if backup is not None:
        if not backup.is_dir():
            raise HermesSetupError('The previous Hermes plugin backup is missing; inspect this profile before retrying.')
        if target.exists() or target.is_symlink():
            with tempfile.TemporaryDirectory(prefix='.palimpsest-discard-', dir=home) as temp:
                discard = Path(temp) / 'plugin'
                os.replace(target, discard)
                try:
                    os.replace(backup, target)
                except BaseException:
                    os.replace(discard, target)
                    raise
        else:
            os.replace(backup, target)
    elif target.exists() or target.is_symlink():
        # A successful swap with no backup means this directory was created by
        # this run; remove the failed install rather than leave a partial plugin.
        shutil.rmtree(target, ignore_errors=False)


def _restore_config(cfg: Path, previous: bytes | None, mode: int, pending: bytes) -> None:
    current, _ = _config_snapshot(cfg)
    if current != pending:
        return  # someone changed it after us; never overwrite their edit
    if previous is None:
        cfg.unlink(missing_ok=True)
    else:
        _replace_config(cfg, previous, mode)


def _config_snapshot(path: Path) -> tuple[bytes | None, int]:
    if path.is_symlink():
        raise HermesSetupError('Refusing to modify a linked Hermes configuration.')
    if not path.exists():
        return None, 0o600
    if not path.is_file() or path.stat().st_size > 2_097_152:
        raise HermesSetupError('Hermes configuration is not a bounded regular file.')
    return path.read_bytes(), stat.S_IMODE(path.stat().st_mode) & 0o600


def install_hermes(*, home: Path, endpoint: str, namespace: str, workspace: str,
                   read_token_file: Path, write_token_file: Path, assets: Path, executable: str = 'hermes',
                   ui: bool = True, ui_report: dict | None = None) -> Path:
    """Install the managed provider, CLI and (unless ``ui=False``) dashboard and desktop assets.

    *ui_report*, when given, is filled with ``{component: outcome}`` so callers can show
    which UI components were installed and which were preserved because the profile
    already holds files there that Palimpsest does not own.
    """
    home = home.absolute()
    _safe_root(home)
    plugins = home / 'plugins'
    target = plugins / 'palimpsest'
    cfg = home / 'config.yaml'
    marker = home / 'palimpsest-native.enabled'
    settings = {'endpoint': endpoint, 'namespace': namespace, 'workspace': workspace,
                'hermes_home': str(home.resolve()),
                'auto_approve_background': True, 'read_token_file': str(read_token_file),
                'write_token_file': str(write_token_file)}
    with _install_lock(home):
        try:
            # A previous interrupted run leaves its scratch copy behind; the install
            # lock guarantees no other installer is using these.
            for stale in home.glob('.palimpsest-setup-*'):
                if stale.is_dir() and not stale.is_symlink():
                    shutil.rmtree(stale, ignore_errors=True)
            if plugins.is_symlink():
                raise HermesSetupError('Refusing to install into a linked Hermes plugin directory.')
            if plugins.exists():
                _safe_root(plugins)
            build_version = _build_version()
            full = _payload(assets, settings, build_version, ui)
            files, report = _plan_ui(target, full)
            if _classify(target, files, home) == 'unowned':
                raise HermesSetupError('Refusing to replace an existing Hermes plugin that Palimpsest does not own.')
            _recover_backup(home, target)
            files, report = _plan_ui(target, full)
            receipt = _ownership_receipt(files, build_version)
            state = _classify(target, files, home)
            if state == 'unowned':
                raise HermesSetupError('Refusing to replace an existing Hermes plugin that Palimpsest does not own.')
            info = _probe(executable, home, 'preflight')
            _verify_host(executable, home, info)
            for token_file in (read_token_file, write_token_file):
                if not token_file.is_absolute() or not token_file.resolve().is_relative_to(home.resolve()):
                    raise HermesSetupError('Hermes authority token files must be inside the selected profile.')
            client = AuthorityClient(endpoint, namespace, workspace, _private_token(read_token_file), _private_token(write_token_file))
            client.health()
            client.health(write=True)
            previous, mode = _config_snapshot(cfg)
            with tempfile.TemporaryDirectory(prefix='.palimpsest-setup-', dir=home) as temp:
                root = Path(temp)
                if previous is not None:
                    _replace_config(root / cfg.name, previous, 0o600)
                _select_provider(executable, root, info)
                pending, _ = _config_snapshot(root / cfg.name)
                if pending is None or _config_snapshot(cfg)[0] != previous:
                    raise HermesSetupError('Hermes config changed during setup; nothing was activated.')
                needs_write = state != 'current' or not _receipt_matches(target, receipt)
                backup: Path | None = None
                retained_backup: Path | None = None
                if needs_write:
                    current_owned = _managed_entries(target) if target.exists() else None
                    if current_owned is None and target.exists():
                        legacy = _legacy_owned(target, home)
                        current_owned = (None, legacy) if legacy is not None else None
                    if current_owned is not None:
                        retained_backup = home / f"{_BACKUP}-{current_owned[1]['version']}"
                        if retained_backup.exists() or retained_backup.is_symlink():
                            raise HermesSetupError('A retained Palimpsest version backup already exists; inspect it before retrying.')
                    if not plugins.exists():
                        plugins.mkdir(mode=0o700)
                    previously_owned = _owned_names(target) if target.exists() else set()
                    staged = _stage_plugin(home, files, receipt)
                    try:
                        if target.exists():
                            _carry_extensions(target, staged, set(files) | previously_owned | {RECEIPT})
                        _private_directories(staged)
                        backup = _exchange(staged, target, home)
                    finally:
                        if staged.exists():
                            shutil.rmtree(staged, ignore_errors=True)
                if needs_write and not (_classify(target, files, home) == 'current'
                                        and _receipt_matches(target, receipt)):
                    _rollback_plugin(home, target, backup)
                    raise HermesSetupError('The staged Hermes plugin did not read back as installed; nothing was activated.')
                try:
                    _replace_config(cfg, pending, mode)
                    _verify_activation(executable, home)
                except BaseException:
                    try:
                        _restore_config(cfg, previous, mode, pending)
                    finally:
                        if needs_write:
                            _rollback_plugin(home, target, backup)
                    raise
                if backup is not None and backup.is_dir():
                    if retained_backup is not None:
                        os.replace(backup, retained_backup)
            # The host CLI scaffolds a profile skeleton inside the staged home; the
            # install lock is still held, so sweeping ours is safe.
            for stale in home.glob('.palimpsest-setup-*'):
                if stale.is_dir() and not stale.is_symlink():
                    shutil.rmtree(stale, ignore_errors=True)
            if ui_report is not None:
                ui_report.update(report if ui else {name: 'opted out' for name in _UI_COMPONENTS})
            return target
        except (AuthorityClientError, OSError):
            raise HermesSetupError('Hermes setup could not confirm the authority or complete the profile install.') from None