"""Install and verify the Palimpsest memory slot for a local OpenClaw host.

This module owns *setup*, not the plugin runtime. It deliberately delegates every
configuration mutation to the official ``openclaw`` CLI (``plugins install`` and
``openclaw config set``) so JSON5 comments, migrations and host validation are
handled by the host itself. Nothing here rewrites ``openclaw.json`` directly.

Safety boundaries:

* credentials come only from ``PALIMPSEST_READ_TOKEN`` / ``PALIMPSEST_WRITE_TOKEN``
  in the Gateway environment; they are never written to config, returned, or
  included in an error (values are redacted from captured CLI output);
* an unrelated plugin that already uses the memory slot, or an unowned
  ``palimpsest-memory`` install, is refused before ``--force`` is used;
* the config file is copied before the first mutation, and a failed install
  restores the prior config and plugin directory;
* verification uses the live CLI: ``plugins inspect`` plus the real
  ``memory status`` health report. No test write, reindex or model call.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

__all__ = ["OpenClawSetupError", "install_openclaw", "restore_openclaw_config"]

PLUGIN_ID = "palimpsest-memory"
PACKAGE_NAME = "palimpsest-openclaw-memory"
READ_ENV = "PALIMPSEST_READ_TOKEN"
WRITE_ENV = "PALIMPSEST_WRITE_TOKEN"

_ENTRY_PATH = f"plugins.entries.{PLUGIN_ID}"
_SLOT_PATH = "plugins.slots.memory"
_SCOPE_SEGMENT = re.compile(r"[A-Za-z0-9._:-]+")
_SECRET_LIKE = re.compile(r"(token|secret|credential|password|passwd|bearer|api[-_]?key)", re.I)
_RUNTIME_FILES = ("index.js", "package.json", "openclaw.plugin.json")
_MIN_HOST_VERSION = (2026, 11, 11)
_MAX_OUTPUT = 700


class OpenClawSetupError(RuntimeError):
    """OpenClaw setup was refused, failed, or could not be verified safely."""


@dataclass(frozen=True)
class _Plugin:
    root: Path
    version: str
    config_defaults: dict
    min_host_version: tuple


@dataclass(frozen=True)
class _CommandResult:
    returncode: int
    parsed: object
    text: str
    stdout: str


def _fail(message: str) -> OpenClawSetupError:
    return OpenClawSetupError(message)


def _tail(text: str, limit: int = _MAX_OUTPUT) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else "…" + text[-limit:]


def _redact(text: str, env: Mapping[str, str]) -> str:
    for name in (READ_ENV, WRITE_ENV):
        value = env.get(name)
        if isinstance(value, str) and len(value) >= 8:
            text = text.replace(value, "[redacted]")
    return text


def _parse_json(text: str):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    return None


def _error_message(parsed) -> str | None:
    if isinstance(parsed, dict) and parsed.get("ok") is False:
        error = parsed.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
    return None


def _run(argv: list[str], env: dict, *, timeout: int = 180) -> _CommandResult:
    try:
        completed = subprocess.run(
            argv, env=env, capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        raise _fail(f"OpenClaw command timed out after {timeout}s: {Path(argv[0]).name}") from None
    except OSError as exc:
        raise _fail(f"Cannot run the OpenClaw CLI ({Path(argv[0]).name}): {exc.strerror or exc}") from None
    stdout = _redact(completed.stdout or "", env)
    text = stdout + _redact(completed.stderr or "", env)
    return _CommandResult(completed.returncode, _parse_json(stdout), text, stdout)


def _run_checked(argv: list[str], env: dict, *, timeout: int = 180) -> _CommandResult:
    result = _run(argv, env, timeout=timeout)
    if result.returncode != 0:
        message = _error_message(result.parsed) or _tail(result.text) or "no diagnostic output"
        raise _fail(f"OpenClaw command failed: {message}")
    return result


def _cli_json(cli: list[str], args: list[str], env: dict, *, timeout: int = 180):
    result = _run([*cli, *args], env, timeout=timeout)
    if result.returncode != 0:
        message = _error_message(result.parsed) or _tail(result.text) or "no diagnostic output"
        raise _fail(f"OpenClaw {' '.join(args[:2])} failed: {message}")
    if result.parsed is None:
        raise _fail(f"OpenClaw {' '.join(args[:2])} did not return JSON: {_tail(result.text)}")
    return result.parsed


def _version_tuple(text: str) -> tuple | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(part) for part in match.groups()) if match else None


def _format_version(version: tuple) -> str:
    return ".".join(str(part) for part in version)


def _node_supported(version: tuple) -> bool:
    major, minor = version[0], version[1]
    if major == 24:
        return minor >= 16
    if major >= 26:
        return major > 26 or minor >= 1
    return False


def _node_version(node: Path, env: dict) -> tuple | None:
    result = _run([str(node), "--version"], env, timeout=20)
    return _version_tuple(result.stdout)


def _find_node(env: dict) -> Path:
    explicit = env.get("OPENCLAW_NODE") or env.get("NODE")
    if explicit:
        node = Path(explicit)
        version = _node_version(node, env) if node.exists() else None
        if version is None or not _node_supported(version):
            raise _fail("OPENCLAW_NODE must name a supported Node.js (>=24.16 <25 or >=26.1)")
        return node
    seen, candidates = set(), []
    for directory in (env.get("PATH") or "").split(os.pathsep):
        if not directory:
            continue
        for name in ("node", "nodejs"):
            candidate = Path(directory) / name
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if str(resolved) in seen or not resolved.is_file():
                continue
            seen.add(str(resolved))
            version = _node_version(resolved, env)
            if version and _node_supported(version):
                candidates.append((version, resolved))
    if not candidates:
        raise _fail("OpenClaw requires Node.js >=24.16 <25 or >=26.1, and no supported node was found on PATH")
    candidates.sort(reverse=True)
    return candidates[0][1]


def _resolve_cli(executable: str, env: dict) -> tuple[list[str], tuple]:
    executable = str(executable or "").strip()
    if not executable or any(char.isspace() for char in executable):
        raise _fail("executable must be one path or command name")
    target = None
    if os.sep in executable or (os.altsep and os.altsep in executable):
        candidate = Path(executable).expanduser()
        if candidate.is_file():
            target = candidate
    else:
        found = shutil.which(executable, path=env.get("PATH"))
        if found:
            target = Path(found)
        elif Path(executable).expanduser().is_file():
            target = Path(executable).expanduser()
    if target is None:
        raise _fail(f"OpenClaw CLI not found: {executable}. Install OpenClaw or pass its executable path.")
    target = target.resolve()
    if target.suffix.lower() in {".js", ".mjs", ".cjs"}:
        cli = [str(_find_node(env)), str(target)]
    else:
        cli = [str(target)]
    result = _run([*cli, "--version"], env, timeout=60)
    version = _version_tuple(result.stdout)
    if result.returncode != 0 or version is None:
        raise _fail(
            f"Unable to read the OpenClaw version from {target}: "
            f"{_error_message(result.parsed) or _tail(result.text)}"
        )
    return cli, version


def _parse_min_version(value, default: tuple = _MIN_HOST_VERSION) -> tuple:
    if isinstance(value, str):
        parsed = re.search(r"(\d+)\.(\d+)\.(\d+)", value)
        if parsed:
            return tuple(int(part) for part in parsed.groups())
    return default


def _load_plugin(plugin_dir: Path) -> _Plugin:
    if not isinstance(plugin_dir, Path):
        plugin_dir = Path(plugin_dir)
    root = plugin_dir.expanduser().resolve()
    if not root.is_dir():
        raise _fail(f"plugin_dir is not a directory: {root}")
    for name in _RUNTIME_FILES:
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise _fail(f"plugin_dir is missing a regular {name}: {root}")
    lib = root / "lib"
    if not lib.is_dir() or not any(path.is_file() and not path.is_symlink() for path in lib.glob("*.js")):
        raise _fail(f"plugin_dir is missing lib/*.js: {root}")
    try:
        manifest = json.loads((root / "openclaw.plugin.json").read_text())
        package = json.loads((root / "package.json").read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise _fail(f"Cannot read the packaged OpenClaw plugin manifest: {exc}") from None
    if not isinstance(manifest, dict) or manifest.get("id") != PLUGIN_ID:
        raise _fail(f"plugin_dir manifest id must be {PLUGIN_ID!r}")
    if manifest.get("kind") != "memory":
        raise _fail("plugin_dir manifest kind must be 'memory'")
    if not isinstance(package, dict) or package.get("name") != PACKAGE_NAME:
        raise _fail(f"plugin_dir package name must be {PACKAGE_NAME!r}")
    version = package.get("version")
    if not isinstance(version, str) or not re.match(r"^\d+\.\d+\.\d+$", version):
        raise _fail("plugin_dir package version is missing or invalid")
    schema = manifest.get("configSchema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        raise _fail("plugin_dir manifest has no configSchema.properties")
    defaults = {}
    for name, spec in properties.items():
        if _SECRET_LIKE.search(str(name)):
            raise _fail(f"plugin_dir configSchema must not declare a credential setting: {name}")
        if not isinstance(spec, dict) or "default" not in spec:
            raise _fail(f"plugin_dir configSchema setting has no default: {name}")
        defaults[name] = spec["default"]
    for name in ("endpoint", "namespace", "workspace"):
        if name not in defaults:
            raise _fail(f"plugin_dir configSchema is missing {name}")
    compat = package.get("openclaw")
    compat = compat.get("compat") if isinstance(compat, dict) else None
    min_host = compat.get("pluginApi") if isinstance(compat, dict) else None
    return _Plugin(root, version, defaults, _parse_min_version(min_host))


def _normalize_endpoint(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise _fail("endpoint must be a non-empty loopback MCP URL")
    if any(ord(char) < 0x20 or char.isspace() for char in value):
        raise _fail("endpoint must not contain whitespace or control characters")
    if "?" in value or "#" in value:
        raise _fail("endpoint must not carry a query or fragment")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise _fail("endpoint is not a valid URL") from None
    if parts.scheme.lower() != "http":
        raise _fail("endpoint must use http on loopback")
    if parts.username or parts.password:
        raise _fail("endpoint must not embed credentials")
    if parts.path != "/mcp":
        raise _fail("endpoint path must be exactly /mcp")
    host = (parts.hostname or "").lower()
    if host not in {"127.0.0.1", "::1"}:
        raise _fail("endpoint must be loopback (127.0.0.1 or [::1])")
    if not port:
        raise _fail("endpoint must name an explicit port")
    if not 1 <= port <= 65535:
        raise _fail("endpoint port is invalid")
    return f"http://[::1]:{port}/mcp" if host == "::1" else f"http://127.0.0.1:{port}/mcp"


def _normalize_scope(value: str, name: str) -> str:
    parts = (value.split("/") if name == "namespace" else [value]) if isinstance(value, str) and len(value) <= 64 else []
    if not parts or any(not _SCOPE_SEGMENT.fullmatch(part) for part in parts):
        suffix = ", with optional slash separators" if name == "namespace" else ""
        raise _fail(f"{name} must be 1-64 characters of letters, digits, dot, colon, underscore or dash{suffix}")
    return value


def _preflight_credentials(env: Mapping[str, str]) -> dict:
    state = {}
    for name in (READ_ENV, WRITE_ENV):
        value = env.get(name)
        if value is None or value == "":
            state[name] = None
            continue
        if not isinstance(value, str) or not re.match(r"^[\x21-\x7e]{32,8192}$", value):
            raise _fail(f"{name} must be 32-8192 printable non-space ASCII characters")
        state[name] = value
    if state[READ_ENV] and state[WRITE_ENV] and state[READ_ENV] == state[WRITE_ENV]:
        raise _fail("read and write credentials must be distinct role tokens")
    return state


def _cli_env(config_path: Path | None) -> dict:
    env = dict(os.environ)
    env.setdefault("NO_COLOR", "1")
    if config_path is not None:
        path = Path(os.path.abspath(Path(config_path).expanduser()))
        # Keep config and plugin state in the same isolated root. An ambient
        # OPENCLAW_STATE_DIR belongs to another profile and must not capture an
        # install that was explicitly pointed at this config file.
        env["OPENCLAW_CONFIG_PATH"] = str(path)
        env["OPENCLAW_STATE_DIR"] = str(path.parent)
    return env


def _config_file(cli: list[str], env: dict, config_path: Path | None) -> Path:
    result = _run_checked([*cli, "config", "file"], env, timeout=60)
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    lines = [line for line in lines if line.startswith("/") or line.startswith("~")]
    if not lines:
        raise _fail(f"OpenClaw did not report a config file: {_tail(result.text)}")
    reported = Path(os.path.abspath(Path(lines[-1]).expanduser()))
    if config_path is not None and reported != Path(os.path.abspath(Path(config_path).expanduser())):
        raise _fail(f"OpenClaw ignored the requested config path (reported {reported})")
    return reported


def _config_get(cli: list[str], env: dict, path: str):
    result = _run([*cli, "config", "get", path, "--json"], env, timeout=120)
    message = _error_message(result.parsed)
    if result.returncode != 0:
        if message and re.search(r"unset|not set", message, re.I):
            return None
        raise _fail(f"OpenClaw config get {path} failed: {message or _tail(result.text)}")
    if result.parsed is None:
        raise _fail(f"OpenClaw config get {path} did not return JSON: {_tail(result.text)}")
    return result.parsed


def _config_set(cli: list[str], env: dict, path: str, value, *, strict_json: bool) -> None:
    argv = [*cli, "config", "set", path]
    if strict_json:
        argv.extend([json.dumps(value, separators=(",", ":"), ensure_ascii=True), "--strict-json"])
    else:
        argv.append(str(value))
    result = _run(argv, env, timeout=120)
    if result.returncode != 0:
        message = _error_message(result.parsed) or _tail(result.text)
        raise _fail(f"OpenClaw config set {path} failed: {message}")


def _plugins_list(cli: list[str], env: dict) -> dict:
    listing = _cli_json(cli, ["plugins", "list", "--json"], env, timeout=120)
    if not isinstance(listing, dict) or not isinstance(listing.get("plugins"), list):
        raise _fail("OpenClaw plugins list returned an unexpected shape")
    return listing


def _inspect(cli: list[str], env: dict, plugin_id: str) -> dict:
    inspected = _cli_json(cli, ["plugins", "inspect", plugin_id, "--json"], env, timeout=120)
    if not isinstance(inspected, dict) or not isinstance(inspected.get("plugin"), dict):
        raise _fail(f"OpenClaw plugins inspect {plugin_id} returned an unexpected shape")
    return inspected


def _plugin_entries(listing: dict) -> dict:
    return {item.get("id"): item for item in listing["plugins"] if isinstance(item, dict)}


def _runtime_files(root: Path) -> list[Path]:
    files = [root / name for name in _RUNTIME_FILES]
    files.extend(sorted(path for path in (root / "lib").glob("*.js") if path.is_file()))
    return files


def _tree_matches(plugin: _Plugin, root: Path) -> bool:
    if not root.is_dir() or root.is_symlink():
        return False
    for source in _runtime_files(plugin.root):
        target = root / source.relative_to(plugin.root)
        try:
            if not target.is_file() or target.is_symlink():
                return False
            if source.read_bytes() != target.read_bytes():
                return False
        except OSError:
            return False
    return True


def _expected_entry(plugin: _Plugin, endpoint: str, namespace: str, workspace: str) -> dict:
    config = dict(plugin.config_defaults)
    config.update({"endpoint": endpoint, "namespace": namespace, "workspace": workspace})
    return {"enabled": True, "hooks": {"allowConversationAccess": True}, "config": config}


def _entry_matches(entry, expected: dict) -> bool:
    return (
        isinstance(entry, dict)
        and set(entry) == {"enabled", "hooks", "config"}
        and entry.get("enabled") is True
        and entry.get("hooks") == {"allowConversationAccess": True}
        and entry.get("config") == expected["config"]
    )


def _backup_config(config: Path) -> Path | None:
    if not config.exists():
        return None
    if config.is_symlink():
        raise _fail(f"Refusing to modify a symlinked OpenClaw config: {config}")
    if not config.is_file():
        raise _fail(f"OpenClaw config is not a regular file: {config}")
    backup = config.with_name(config.name + ".palimpsest-backup")
    if backup.is_symlink():
        raise _fail(f"Refusing to overwrite a symlinked config backup: {backup}")
    # Refresh each run: the backup must describe the state this call mutates.
    try:
        shutil.copy2(config, backup)
    except OSError as exc:
        raise _fail(f"Cannot back up the OpenClaw config before setup: {exc}") from None
    return backup


def _write_atomic(path: Path, content: bytes, mode_from: Path | None = None) -> None:
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f".{path.name}.palimpsest-{os.getpid()}.tmp"
    temporary.write_bytes(content)
    if mode_from is not None and mode_from.exists():
        shutil.copymode(mode_from, temporary)
    os.replace(temporary, path)


def restore_openclaw_config(*, config_path: Path, backup_path: Path) -> Path:
    """Restore a config file from an installer backup without touching the CLI."""
    raw_config = Path(config_path).expanduser()
    if raw_config.is_symlink():
        raise _fail(f"Refusing to modify a symlinked OpenClaw config: {raw_config}")
    config_path = Path(os.path.abspath(raw_config))
    backup_path = Path(backup_path).expanduser()
    if not backup_path.is_file():
        raise _fail(f"Config backup does not exist: {backup_path}")
    _write_atomic(config_path, backup_path.read_bytes(), mode_from=backup_path)
    return config_path


def _redact_config_secrets(entry: dict) -> None:
    for key in entry.get("config", {}):
        if _SECRET_LIKE.search(str(key)):
            raise _fail("OpenClaw config entry contains a credential-like setting; credentials belong in the environment")


def _verify(
    cli: list[str],
    env: dict,
    plugin: _Plugin,
    expected: dict,
    config: Path,
    scope: tuple,
    credentials: dict,
) -> dict:
    inspect = _inspect(cli, env, PLUGIN_ID)
    detail = inspect["plugin"]
    if detail.get("id") != PLUGIN_ID:
        raise _fail("OpenClaw did not report the installed Palimpsest plugin")
    if detail.get("packageName") != PACKAGE_NAME or detail.get("kind") != "memory":
        raise _fail("OpenClaw installed a different plugin under the palimpsest-memory id")
    if detail.get("enabled") is not True or detail.get("memorySlotSelected") is not True:
        raise _fail("OpenClaw did not enable palimpsest-memory as the selected memory slot")
    if detail.get("status") != "loaded":
        raise _fail(f"OpenClaw did not load palimpsest-memory (status={detail.get('status')})")
    root = detail.get("rootDir")
    if not isinstance(root, str) or not Path(root).is_dir():
        raise _fail("OpenClaw plugins inspect did not report an installed plugin directory")
    install = inspect.get("install") if isinstance(inspect.get("install"), dict) else {}
    install_path = install.get("installPath")
    if install_path is not None and Path(install_path).resolve() != Path(root).resolve():
        raise _fail("OpenClaw plugins inspect reported an inconsistent install directory")

    slot = _config_get(cli, env, _SLOT_PATH)
    if slot != PLUGIN_ID:
        raise _fail(f"OpenClaw memory slot is {slot!r}, expected {PLUGIN_ID!r}")
    entry = _config_get(cli, env, _ENTRY_PATH)
    if not _entry_matches(entry, expected):
        raise _fail("OpenClaw config does not match the requested Palimpsest configuration")
    _redact_config_secrets(entry)

    status = _cli_json(cli, ["memory", "status", "--json"], env, timeout=180)
    if not isinstance(status, list) or not status:
        raise _fail("OpenClaw memory status returned no agents")
    health = None
    for agent in status:
        if not isinstance(agent, dict) or agent.get("provider") != PLUGIN_ID:
            provider = agent.get("provider") if isinstance(agent, dict) else agent
            raise _fail(f"OpenClaw memory status selected provider {provider!r}, expected {PLUGIN_ID!r}")
        report = agent.get("health")
        if not isinstance(report, dict) or not isinstance(report.get("status"), str):
            raise _fail("OpenClaw memory status did not report Palimpsest health")
        health = report
    if not isinstance(health, dict):
        raise _fail("OpenClaw memory status did not report Palimpsest health")
    state = health["status"]
    if state not in {"ready", "degraded", "unavailable"}:
        raise _fail(f"OpenClaw memory status reported an unhealthy Palimpsest slot: {state}")
    if state == "unavailable" and credentials[READ_ENV]:
        raise _fail(
            "OpenClaw memory status could not authenticate to the Palimpsest authority: "
            + _tail(str(health.get("message") or "unavailable"))
        )
    details = health.get("details")
    if isinstance(details, dict):
        if details.get("namespace") not in (None, scope[0]) or details.get("workspace") not in (None, scope[1]):
            raise _fail("OpenClaw memory status reported a different authority scope")

    if config.exists():
        text = config.read_text(errors="replace")
        for name in (READ_ENV, WRITE_ENV):
            value = credentials[name]
            if value and value in text:
                raise _fail(f"Refusing to leave {name} material in the OpenClaw config")
    return {
        "plugin_id": PLUGIN_ID,
        "package_name": PACKAGE_NAME,
        "plugin_version": plugin.version,
        "config_path": str(config),
        "install_path": str(Path(root).resolve()),
        "memory_slot": PLUGIN_ID,
        "memory_health": {
            "status": state,
            "message": str(health.get("message") or "") or None,
        },
        "credentials": {
            "read": "configured" if credentials[READ_ENV] else "absent",
            "write": "configured" if credentials[WRITE_ENV] else "absent",
        },
        "verified": True,
    }


def _rollback(
    cli: list[str],
    env: dict,
    *,
    config: Path,
    backup: Path | None,
    config_existed: bool,
    install_path: Path,
    install_attempted: bool,
    prior_tree: Path | None,
) -> list[str]:
    problems = []
    if install_attempted:
        result = _run([*cli, "plugins", "uninstall", PLUGIN_ID, "--force"], env, timeout=180)
        if result.returncode != 0:
            problems.append("plugin uninstall failed")
        try:
            if install_path.is_dir() and not install_path.is_symlink():
                shutil.rmtree(install_path)
        except OSError:
            problems.append("plugin directory cleanup failed")
        if prior_tree is not None and prior_tree.is_dir():
            try:
                shutil.copytree(prior_tree, install_path, symlinks=True)
            except OSError:
                problems.append("previous plugin directory restore failed")
    try:
        if backup is not None:
            restore_openclaw_config(config_path=config, backup_path=backup)
        elif not config_existed and config.exists() and not config.is_symlink():
            config.unlink()
    except (OSError, OpenClawSetupError):
        problems.append("config restore failed")
    return problems


def install_openclaw(
    *,
    plugin_dir: Path,
    endpoint: str,
    namespace: str,
    workspace: str,
    config_path: Path | None,
    executable: str = "openclaw",
) -> dict:
    """Install, configure and verify Palimpsest as the OpenClaw memory slot.

    ``plugin_dir`` is the packaged plugin package root (``index.js``, ``lib/``,
    ``openclaw.plugin.json`` and ``package.json``). Every host mutation goes
    through the official CLI; credentials are read only from the process
    environment and never persisted. The returned mapping is credential-free.
    """
    plugin = _load_plugin(plugin_dir)
    if config_path is not None and Path(config_path).is_symlink():
        raise _fail(f"Refusing to modify a symlinked OpenClaw config: {config_path}")
    endpoint = _normalize_endpoint(endpoint)
    namespace = _normalize_scope(namespace, "namespace")
    workspace = _normalize_scope(workspace, "workspace")
    credentials = _preflight_credentials(os.environ)

    env = _cli_env(config_path)
    cli, host_version = _resolve_cli(executable, env)
    if host_version < _MIN_HOST_VERSION or host_version < plugin.min_host_version:
        raise _fail(
            f"OpenClaw {_format_version(host_version)} is older than the plugin requirement "
            f"{_format_version(max(_MIN_HOST_VERSION, plugin.min_host_version))}"
        )
    config = _config_file(cli, env, config_path)
    if config.is_symlink():
        raise _fail(f"Refusing to modify a symlinked OpenClaw config: {config}")
    state_dir = Path(env.get("OPENCLAW_STATE_DIR") or config.parent).expanduser().resolve()
    install_path = state_dir / "extensions" / PLUGIN_ID

    expected = _expected_entry(plugin, endpoint, namespace, workspace)
    listing = _plugins_list(cli, env)
    entries = _plugin_entries(listing)
    existing = entries.get(PLUGIN_ID)

    if existing is None:
        if install_path.exists() or install_path.is_symlink():
            raise _fail(f"An unowned Palimpsest plugin directory already exists: {install_path}")
        existing_root = None
    else:
        detail = _inspect(cli, env, PLUGIN_ID)["plugin"]
        if detail.get("packageName") != PACKAGE_NAME or detail.get("kind") != "memory":
            raise _fail("An unrelated plugin already uses the palimpsest-memory id; refusing to replace it")
        root = detail.get("rootDir")
        if isinstance(root, str) and Path(root).is_symlink():
            raise _fail("Refusing to replace a symlinked Palimpsest plugin install")
        existing_root = Path(root).resolve() if isinstance(root, str) else None

    slot = _config_get(cli, env, _SLOT_PATH)
    if slot not in (None, PLUGIN_ID):
        owner = entries.get(slot)
        if owner is None:
            raise _fail(f"OpenClaw memory slot references an unknown plugin: {slot}")
        if owner.get("origin") != "bundled":
            raise _fail(
                f"OpenClaw memory slot is already held by another plugin ({slot}); "
                "refusing to replace it silently"
            )

    content_match = existing_root is not None and _tree_matches(plugin, existing_root)
    if existing_root is not None and not content_match and existing_root != install_path:
        raise _fail(
            f"Refusing to replace a Palimpsest plugin installed outside the managed extension "
            f"directory ({existing_root}); uninstall it first"
        )
    config_existed = config.exists()
    slot_ok = slot == PLUGIN_ID
    entry_ok = _entry_matches(_config_get(cli, env, _ENTRY_PATH), expected)
    needs_mutation = not (content_match and slot_ok and entry_ok)
    # Only snapshot a config we are about to change: an idempotent run must not
    # replace the pre-install backup with the already-installed state.
    if needs_mutation:
        backup = _backup_config(config)
    else:
        candidate = config.with_name(config.name + ".palimpsest-backup")
        backup = candidate if candidate.is_file() and not candidate.is_symlink() else None
    install_attempted = False
    mutated = False
    prior_tree = None
    prior_temp = None
    try:
        if not content_match:
            if existing_root is not None and existing_root.is_dir():
                prior_temp = Path(tempfile.mkdtemp(prefix="palimpsest-openclaw-"))
                prior_tree = prior_temp / "plugin"
                shutil.copytree(existing_root, prior_tree, symlinks=True)
            install_attempted = True
            # OpenClaw 2026.11.11 treats a local path as an untrusted source and
            # cancels without --force. The packaged manifest id/kind, package
            # name, install path, existing plugin identity and memory slot were
            # checked above; --force accepts this local artifact, never a
            # collision with an unrelated plugin or slot owner.
            result = _run(
                [*cli, "plugins", "install", str(plugin.root), "--force", "--accept-capabilities"],
                env,
                timeout=300,
            )
            if result.returncode != 0:
                message = _error_message(result.parsed) or _tail(result.text)
                raise _fail(f"OpenClaw plugins install failed: {message}")
            after = _plugin_entries(_plugins_list(cli, env))
            if PLUGIN_ID not in after:
                raise _fail("OpenClaw did not install palimpsest-memory: " + _tail(result.text))
            installed = _inspect(cli, env, PLUGIN_ID)["plugin"]
            installed_root = installed.get("rootDir")
            if not isinstance(installed_root, str) or not _tree_matches(plugin, Path(installed_root)):
                raise _fail("OpenClaw did not install the packaged Palimpsest files: " + _tail(result.text))
        elif existing_root is not None:
            # The installed tree is already exactly the packaged tree.
            install_path = existing_root

        if not slot_ok:
            _config_set(cli, env, _SLOT_PATH, PLUGIN_ID, strict_json=False)
            mutated = True
        if not entry_ok:
            _config_set(cli, env, _ENTRY_PATH, expected, strict_json=True)
            mutated = True

        result = _verify(
            cli,
            env,
            plugin,
            expected,
            config,
            (namespace, workspace),
            credentials,
        )
    except Exception as exc:
        if install_attempted or mutated:
            problems = _rollback(
                cli,
                env,
                config=config,
                backup=backup,
                config_existed=config_existed,
                install_path=install_path,
                install_attempted=install_attempted,
                prior_tree=prior_tree,
            )
            suffix = f" (rolled back: {', '.join(problems)})" if problems else " (changes rolled back)"
        else:
            suffix = ""
        if isinstance(exc, OpenClawSetupError):
            raise OpenClawSetupError(str(exc) + suffix) from None
        raise _fail(f"OpenClaw setup failed: {exc}{suffix}") from None
    finally:
        if prior_temp is not None:
            shutil.rmtree(prior_temp, ignore_errors=True)

    result.update(
        {
            "endpoint": endpoint,
            "namespace": namespace,
            "workspace": workspace,
            "config_backup": str(backup) if backup is not None else None,
            "changed": mutated or install_attempted,
            "host_version": _format_version(host_version),
        }
    )
    return result
