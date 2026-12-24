"""Unified, explicit setup entry point for an agent memory backend.

One command that can do three different things, deliberately kept apart:

``local``
    Install (or repair) a local SQLite-backed MCP server for one coding client
    and, on request, prove it with a real MCP initialize/health probe.
``connect``
    Attach to an OpenSearch *authority that already exists*: verify the exact
    scope with the dedicated read and write credentials, then optionally wire
    a host client that supports that transport. Never creates anything.
``create-opensearch``
    Prepare a *new* self-hosted OpenSearch authority from the shipped backend
    contract. It validates configuration with the shipped validator, writes an
    optional non-secret environment file, and prints the exact operator
    commands. Initialization is a separate, explicit ``--apply-initialization``
    step; nothing is migrated, deleted or provisioned implicitly.

``repair``
    Runtime recovery only: verify a replacement MCP runtime and atomically
    retarget the owner-managed launcher state, leaving client configuration and
    the database untouched.

Rules this tool follows on purpose:

* Creating an authority and connecting to one are separate commands.
* An ambiguous request, or one missing credentials, is refused. There is no
  fallback to SQLite, and no default backend is guessed.
* Secrets are read from token files or the environment and are never echoed,
  never written into a plan, and never placed in a client configuration.
* Every operation is re-runnable; a re-run either verifies or refuses, and a
  refusal never leaves a half-written configuration behind.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from . import client_setup
from . import client_setup_common as common

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
CODING_CLIENTS = ("claude", "codex", "opencode")
HOST_CLIENTS = ("hermes", "openclaw")
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
SHARED_MOUNT_PREFIXES = ("/mnt/", "/media/", "/net/", "/Volumes/")
AUTHORITY_HEALTH_FIELDS = (
    "status",
    "engine",
    "memory_backend",
    "authoritative",
    "namespace",
    "workspace",
    "embedding_dimension",
    "credential_role",
    "schema",
)


class SetupError(ValueError):
    """A requested setup step is unsafe, ambiguous, or not satisfiable."""


def _emit(payload):
    print(json.dumps(payload, indent=2, sort_keys=True))


def _fail(message):
    raise SetupError(message)


def _database_path(value):
    path = Path(value).expanduser() if value else common.DEFAULT_DB
    if not path.is_absolute():
        _fail(
            "--db must be an absolute local path; this tool does not guess a data directory"
        )
    if path.is_symlink():
        _fail("refuse a symlinked database path")
    return path


def _ensure_directory(path):
    if path.exists():
        if not path.is_dir():
            _fail(f"{path} exists and is not a directory")
        return False
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return True


def _token_from_file(value, label):
    if not value:
        return None, None
    path = Path(value).expanduser()
    if not path.is_absolute():
        _fail(f"{label} must be an absolute path")
    if path.is_symlink() or not path.is_file():
        _fail(f"{label} must be a regular owner-private file")
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        _fail(f"{label} is readable by group or others; restrict it to the owner first")
    try:
        token = path.read_text().strip()
    except OSError:
        _fail(f"{label} is unreadable")
    if not token:
        _fail(f"{label} is empty")
    return str(path), token


def _authority_probe(read_status, write_status):
    """Sanitized probe report: fixed fields only, never the endpoint or tokens."""
    report = {"ok": False, "read_ok": False, "write_ok": None}
    if isinstance(read_status, dict):
        report["read"] = {
            key: read_status[key]
            for key in AUTHORITY_HEALTH_FIELDS
            if key in read_status
        }
        report["read_ok"] = read_status.get("authoritative") is True
    if isinstance(write_status, dict):
        report["write"] = {
            key: write_status[key]
            for key in AUTHORITY_HEALTH_FIELDS
            if key in write_status
        }
        report["write_ok"] = write_status.get("credential_role") == "write"
    report["ok"] = bool(report["read_ok"] and report["write_ok"] is not False)
    return report


def _summarize_probe(report):
    """Keep probe results small and non-secret: drop the advertised tool list."""
    summary = {
        key: report[key]
        for key in (
            "ok",
            "client",
            "configured",
            "probe_performed",
            "client_executable_available",
            "initialize_ok",
            "health_ok",
        )
        if key in report
    }
    if isinstance(report.get("tool_names"), list):
        summary["tool_count"] = len(report["tool_names"])
    if "error" in report:
        summary["error"] = report["error"]
    return summary


def run_local(args):
    """Install a local SQLite MCP server for one coding client."""
    client = args.client
    if client not in CODING_CLIENTS:
        _fail("local setup supports " + ", ".join(CODING_CLIENTS))
    db = _database_path(args.db)
    created = _ensure_directory(db.parent)
    installed = client_setup.install(
        client,
        path=args.config,
        db=db,
        namespace=args.namespace,
        workspace=args.workspace,
        probe=args.probe,
        timeout=args.timeout,
    )
    readiness = client_setup.diagnose(
        client, path=args.config, probe=args.probe, timeout=args.timeout
    )
    state = client_setup.launcher_state()
    current = client_setup.current_command(client, path=args.config)
    payload = {
        "ok": bool(readiness.get("ok")),
        "action": "local",
        "backend": "sqlite",
        "client": client,
        "config": str(installed),
        "db": str(db),
        "namespace": args.namespace,
        "workspace": args.workspace,
        "launcher_state": str(state),
        "command": current,
        "launcher_managed": bool(current and current[0] == str(state)),
        "data_directory_created": created,
        "readiness": _summarize_probe(readiness),
    }
    if not payload["ok"]:
        payload["action_required"] = _readiness_action(readiness)
    return payload, EXIT_OK if payload["ok"] else EXIT_FAILED


def _readiness_action(report):
    if not isinstance(report, dict) or not report.get("configured"):
        return "re-run: palimpsest-setup local --client <client> --probe"
    if not report.get("probe_performed"):
        return "re-run with --probe to launch the configured MCP server"
    return (
        "install the optional MCP extra and retry: python -m pip install "
        "'palimpsest-memory[mcp]'"
    )


def _resolve_credentials(args):
    """Read both credentials from files or the environment; never echo them."""
    read_file, read_token = _token_from_file(args.read_token_file, "--read-token-file")
    read_source = read_file
    if not read_token:
        read_token = os.environ.get("PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN", "")
        read_source = "environment" if read_token else None
    if not read_token:
        _fail(
            "an authority read credential is required: pass --read-token-file or set "
            "PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN; this tool never falls back "
            "to a local SQLite backend"
        )
    write_file, write_token = _token_from_file(
        args.write_token_file, "--write-token-file"
    )
    write_source = write_file
    if not write_token:
        write_token = os.environ.get("PALIMPSEST_OPENSEARCH_AUTHORITY_WRITE_TOKEN", "")
        write_source = "environment" if write_token else None
    return {
        "read": read_token,
        "read_source": read_source,
        "write": write_token or None,
        "write_source": write_source,
    }


def run_connect(args):
    """Verify, and optionally wire, an existing OpenSearch authority."""
    endpoint, namespace, workspace = args.endpoint, args.namespace, args.workspace
    if not endpoint:
        _fail(
            "connect requires --endpoint (the loopback authority MCP URL); "
            "nothing is guessed and nothing falls back to SQLite"
        )
    if not namespace or not workspace:
        _fail("connect requires an explicit --namespace and --workspace")
    credentials = _resolve_credentials(args)
    payload = {
        "ok": False,
        "action": "connect",
        "backend": "opensearch",
        "endpoint": endpoint,
        "namespace": namespace,
        "workspace": workspace,
        "credential_sources": {
            "read": "token-file"
            if credentials["read_source"] not in (None, "environment")
            else "environment",
            "write": (
                "token-file"
                if credentials["write_source"] not in (None, "environment")
                else ("environment" if credentials["write_source"] else None)
            ),
        },
    }
    from .authority_client import AuthorityClient, AuthorityClientError

    if args.probe:
        try:
            client = AuthorityClient(
                endpoint,
                namespace,
                workspace,
                credentials["read"],
                credentials["write"],
                timeout=args.timeout,
            )
            read_status = client.health()
            write_status = client.health(write=True) if credentials["write"] else None
        except AuthorityClientError as error:
            payload["error"] = str(error)
            payload["action_required"] = (
                "start the loopback authority MCP server, or fix "
                "--endpoint/scope/credentials; no local fallback exists"
            )
            return payload, EXIT_FAILED
        payload["probe"] = _authority_probe(read_status, write_status)
        payload["ok"] = payload["probe"]["ok"]
        if not payload["ok"]:
            payload["action_required"] = (
                "provision a distinct write credential for this scope"
            )
    else:
        payload["probe"] = {"ok": False, "performed": False}
        payload["action_required"] = (
            "re-run with --probe to prove the authority is reachable"
        )
    if not payload["ok"]:
        return payload, EXIT_FAILED
    if args.client:
        payload["host_install"] = _wire_host(args, credentials)
        payload["ok"] = True
    return payload, EXIT_OK


def _wire_host(args, credentials):
    """Delegate host wiring to the existing installer; never invent a transport."""
    from .installer import HostInstallConflict
    from .installer import install as host_install

    if args.client not in HOST_CLIENTS:
        _fail(
            "authority wiring supports "
            + ", ".join(HOST_CLIENTS)
            + "; coding-client configs use the supported stdio local mode"
        )
    if args.client == "hermes":
        if not (args.read_token_file and args.write_token_file):
            _fail(
                "Hermes wiring requires --read-token-file and --write-token-file; "
                "environment tokens are not accepted for this host"
            )
    if args.client == "openclaw" and not (
        os.environ.get("PALIMPSEST_READ_TOKEN")
        and os.environ.get("PALIMPSEST_WRITE_TOKEN")
    ):
        _fail(
            "OpenClaw wiring reads PALIMPSEST_READ_TOKEN and PALIMPSEST_WRITE_TOKEN "
            "from the environment"
        )
    ui_report: dict = {}
    try:
        written = host_install(
            args.client,
            path=args.config,
            endpoint=args.endpoint,
            namespace=args.namespace,
            workspace=args.workspace,
            read_token_file=args.read_token_file,
            write_token_file=args.write_token_file,
            hermes_home=args.hermes_home,
            host_command=args.host_command,
            hermes_ui=not getattr(args, "no_hermes_ui", False),
            hermes_ui_report=ui_report,
        )
    except HostInstallConflict as error:
        _fail(str(error))
    result = {"client": args.client, "path": str(written)}
    if ui_report:
        result["ui"] = ui_report
    return result


def _authority_overlay(args):
    if args.dimension is not None and not 1 <= int(args.dimension) <= 4096:
        _fail("--dimension must be between 1 and 4096")
    overlay = {}
    for key, value in (
        ("URL", args.url),
        ("INDEX", args.index),
        ("DIMENSION", None if args.dimension is None else str(args.dimension)),
        ("AUTH_MODE", args.auth_mode),
        ("CA_FILE", args.ca_file),
        (
            "TIMEOUT",
            None if args.request_timeout is None else str(args.request_timeout),
        ),
        ("ALLOW_REMOTE", "true" if args.allow_remote else None),
    ):
        if value:
            overlay["PALIMPSEST_OPENSEARCH_AUTHORITY_" + key] = value
    for key, value in (
        ("URL", args.embedding_url),
        ("MODEL", args.embedding_model),
        ("ALLOW_REMOTE", "true" if args.allow_remote_embedding else None),
    ):
        if value:
            overlay["REMOTE_GPU_EMBEDDING_" + key] = value
    if os.environ.get("PALIMPSEST_NATIVE_VECTOR_BACKEND"):
        _fail(
            "unset PALIMPSEST_NATIVE_VECTOR_BACKEND: an authority does not accept a "
            "separate derived vector selector"
        )
    return overlay


def _validate_authority(env, namespace, workspace):
    from .opensearch_authority import OpenSearchAuthority

    try:
        OpenSearchAuthority.from_environment(env, namespace, workspace)
    except ValueError as error:
        _fail("rejected by the shipped authority contract: " + str(error))


def _non_secret_environment(env, namespace, workspace):
    lines = [
        "# Palimpsest OpenSearch authority environment (non-secret values only).",
        "# Export the credential variables from your secret manager; this file",
        "# never contains an API key, password or MCP token.",
        "#",
        "# Required secrets, per the shipped contract:",
        "#   PALIMPSEST_OPENSEARCH_AUTHORITY_API_KEY   (auth mode bearer/api_key)",
        "#   PALIMPSEST_OPENSEARCH_AUTHORITY_USERNAME  (auth mode basic)",
        "#   PALIMPSEST_OPENSEARCH_AUTHORITY_PASSWORD  (auth mode basic)",
        "#   REMOTE_GPU_API_KEY                        (if the embedding service needs one)",
        "#   PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN / _WRITE_TOKEN (to serve)",
    ]
    for key in sorted(env):
        if key.startswith(
            ("PALIMPSEST_OPENSEARCH_AUTHORITY_", "REMOTE_GPU_EMBEDDING_")
        ):
            lines.append(f"export {key}={json.dumps(env[key])}")
    lines += [
        "",
        "# Serve one scope with both credentials supplied by the process",
        "# environment (never on the command line):",
    ]
    return "\n".join(lines) + "\n"


def _write_environment_file(path, text, force):
    target = Path(path).expanduser()
    if not target.is_absolute():
        _fail("--env-file must be an absolute path")
    if target.is_symlink():
        _fail("refuse a symlinked environment file")
    if target.exists() and not force:
        _fail(
            "refusing to replace an existing environment file; pass --force-env-file "
            "after reviewing it"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    temporary = target.with_name(target.name + ".palimpsest-temporary")
    temporary.write_text(text)
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)
    return target


def run_create_authority(args):
    """Plan, and only on request initialize, a new self-hosted authority."""
    missing = [
        flag
        for flag, value in (
            ("--url", args.url),
            ("--index", args.index),
            ("--embedding-url", args.embedding_url),
            ("--embedding-model", args.embedding_model),
        )
        if not value
    ]
    if args.dimension is None:
        missing.append("--dimension")
    if missing:
        _fail("create-opensearch requires " + ", ".join(missing))
    overlay = _authority_overlay(args)
    env = {**os.environ, **overlay}
    host = (args.url or "").split("//", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
    remote = host not in LOOPBACK_HOSTS
    if remote and not args.allow_remote_authority:
        _fail(
            "this initializes a dedicated index on a remote cluster; pass "
            "--allow-remote-authority to acknowledge that, after confirming it is "
            "not a production cluster you intend to migrate"
        )
    _validate_authority(env, args.namespace, args.workspace)
    payload = {
        "ok": True,
        "action": "create-opensearch",
        "backend": "opensearch",
        "authority_created": False,
        "namespace": args.namespace,
        "workspace": args.workspace,
        "index": args.index,
        "remote_authority": remote,
        "initialize_command": [
            sys.executable,
            "-m",
            "adapters.palimpsest_mcp_http",
            "--storage-backend",
            "opensearch",
            "--initialize-authority",
            "--namespace",
            args.namespace,
            "--workspace",
            args.workspace,
        ],
        "serve_command": [
            sys.executable,
            "-m",
            "adapters.palimpsest_mcp_http",
            "--storage-backend",
            "opensearch",
            "--namespace",
            args.namespace,
            "--workspace",
            args.workspace,
            "--host",
            "127.0.0.1",
            "--port",
            str(args.port),
        ],
        "notes": [
            "initialization creates the dedicated index if absent and verifies it if it "
            "exists; it never rewrites an incompatible index and never migrates data",
            "export the credential variables from your secret manager; this tool does "
            "not print, store or generate tokens",
        ],
    }
    if args.env_file:
        target = _write_environment_file(
            args.env_file,
            _non_secret_environment(overlay, args.namespace, args.workspace),
            args.force_env_file,
        )
        payload["env_file"] = str(target)
    if not args.apply_initialization:
        payload["apply_required"] = True
        return payload, EXIT_OK
    result = subprocess.run(
        payload["initialize_command"],
        env=env,
        capture_output=True,
        text=True,
        timeout=args.initialize_timeout,
        check=False,
    )
    payload["initialization"] = {
        "executed": True,
        "returncode": result.returncode,
        "verified": result.returncode == 0
        and "OpenSearch authority index verified" in result.stdout,
    }
    payload["authority_created"] = payload["initialization"]["verified"]
    payload["ok"] = payload["initialization"]["verified"]
    if not payload["ok"]:
        payload["error"] = (
            "the shipped initializer did not verify the index; its output "
            "is withheld because it may contain operator configuration"
        )
        payload["action_required"] = (
            "inspect the cluster and the environment, then re-run "
            "the same command; do not delete an index to silence it"
        )
    return payload, EXIT_OK if payload["ok"] else EXIT_FAILED


def run_repair(args):
    """Runtime recovery: verify a replacement runtime, retarget launcher state."""
    state = Path(args.state).expanduser()
    if not state.is_absolute():
        _fail("--state must be an absolute launcher state path")
    payload = {"ok": False, "action": "repair", "launcher_state": str(state)}
    if args.rollback:
        from . import launcher as launcher_engine

        try:
            rolled = common.rollback_launcher(
                state,
                verify=lambda argv: launcher_engine.verify_target(argv, args.timeout),
            )
        except (ValueError, launcher_engine.LauncherError) as error:
            payload["error"] = str(error)
            payload["action_required"] = (
                "the previous launcher state failed validation or the target did not verify; "
                "the active shim is unchanged"
            )
            return payload, EXIT_FAILED
        payload.update(rolled)
        payload["ok"] = True
        return payload, EXIT_OK
    snapshot = common.snapshot_state(state)
    if snapshot is not None:
        try:
            common.read_state(state)
        except ValueError as error:
            payload["error"] = str(error)
            payload["action_required"] = (
                "inspect the launcher state; this tool never "
                "replaces a state file it does not own"
            )
            return payload, EXIT_FAILED
    candidate = common.target()
    payload["candidate"] = candidate
    from . import launcher as launcher_engine

    candidate_prefix = Path(candidate[0]).parent.parent
    try:
        launcher_engine.preflight(candidate_prefix)
        launcher_engine.viability(candidate[0], candidate_prefix, args.timeout)
    except launcher_engine.LauncherError as error:
        payload["error"] = str(error)
        payload["action_required"] = (
            "the replacement venv failed the static preflight or the viability probe; "
            "launcher state left unchanged"
        )
        return payload, EXIT_FAILED
    if args.no_probe:
        payload["probe"] = {"ok": False, "reason": "probe_skipped"}
        _fail("repair requires the candidate MCP handshake; remove --no-probe")
    probe = common.probe_runtime(candidate, args.timeout)
    payload["probe"] = probe
    if not probe.get("ok"):
        payload["error"] = (
            f"candidate MCP runtime did not pass the handshake "
            f"({probe.get('reason')}); launcher state left unchanged"
        )
        payload["action_required"] = (
            "repair from an installation whose environment "
            "satisfies the MCP requirement (mcp>=1.12,<2)"
        )
        return payload, EXIT_FAILED
    payload["launcher"] = common.write_launcher(
        state, candidate, expect=snapshot, probe=False
    )
    payload["ok"] = True
    return payload, EXIT_OK


def _client_check(client, path, probe, timeout):
    report = client_setup.diagnose(client, path=path, probe=probe, timeout=timeout)
    if report.get("ok"):
        state, detail = "ok", "managed entry present"
        if report.get("probe_performed"):
            detail += ", MCP initialize and health verified"
    elif report.get("configured"):
        state, detail = "error", "configured entry did not pass its check"
    else:
        state, detail = "missing", "no managed entry for this client"
    check = {"id": "client:" + client, "state": state, "detail": detail}
    if state != "ok":
        check["action"] = f"palimpsest-setup local --client {client} --probe"
    probe_fields = {
        "ok",
        "initialize_ok",
        "tool_names",
        "health_ok",
        "probe_performed",
        "client_executable_available",
    }
    if report.get("probe_performed"):
        check["probe"] = {key: report[key] for key in probe_fields if key in report}
    return check


def _database_check(value):
    path = _database_path(value)
    check = {"id": "sqlite:database", "db": str(path)}
    if not path.exists():
        check.update(state="missing", detail="no local database yet")
        check["action"] = "palimpsest-setup local --client <client> --probe"
        return check
    if not path.is_file():
        check.update(state="error", detail="path exists and is not a regular file")
        check["action"] = "choose another --db path"
        return check
    mode = path.stat().st_mode & 0o777
    check["mode"] = oct(mode)
    if mode & 0o077:
        check.update(state="warn", detail="database is readable by group or others")
        check["action"] = f"chmod 600 {path}"
    else:
        check.update(state="ok", detail="local database present with owner-only mode")
    if str(path).startswith(SHARED_MOUNT_PREFIXES):
        check.update(state="warn", detail="database is on a shared or removable mount")
        check["action"] = "move the database to local storage"
    return check


def _launcher_check():
    state = client_setup.launcher_state()
    check = {"id": "launcher:state", "launcher_state": str(state)}
    if not state.exists():
        check.update(state="missing", detail="no managed launcher state yet")
        check["action"] = "palimpsest-setup local --client <client>"
        return check
    try:
        text = common.read_state(state)
    except ValueError as error:
        check.update(state="error", detail=str(error))
        check["action"] = "palimpsest-setup repair --state <path>"
        return check
    check.update(
        state="ok",
        detail="launcher state schema accepted",
        target=common.state_target(text),
    )
    mode = state.stat().st_mode & 0o777
    if not mode & 0o100:
        check.update(
            state="error",
            detail="launcher state is not executable",
            action="palimpsest-setup repair --state <path>",
        )
    return check


def _authority_environment_check():
    # An empty variable is not configuration. Shells and test fixtures export
    # keys such as REMOTE_GPU_EMBEDDING_URL='' to *disable* a feature; treating
    # those as configured authority settings would turn a fresh-machine doctor
    # into an error. The shipped contract also reads empty values as absent, so
    # pass it the configured subset only.
    environment = {key: value for key, value in os.environ.items() if value.strip()}
    keys = sorted(
        key
        for key in environment
        if key.startswith(("PALIMPSEST_OPENSEARCH_AUTHORITY_", "REMOTE_GPU_EMBEDDING_"))
    )
    check = {"id": "authority:environment"}
    if not keys:
        check.update(
            state="missing",
            detail="no authority environment configured",
            action="palimpsest-setup connect ... or palimpsest-setup create-opensearch ...",
        )
        return check
    check["settings"] = keys
    from .opensearch_authority import OpenSearchAuthority

    try:
        OpenSearchAuthority.from_environment(
            environment, "doctor-probe", "doctor-probe"
        )
    except ValueError as error:
        check.update(state="error", detail=str(error))
        check["action"] = "correct the listed settings; nothing falls back to SQLite"
        return check
    check.update(
        state="ok", detail="authority environment accepted by the shipped contract"
    )
    return check


def _authority_endpoint_check(args):
    if not args.endpoint:
        return None
    credentials = _resolve_credentials(args)
    from .authority_client import AuthorityClient, AuthorityClientError

    check = {
        "id": "authority:endpoint",
        "endpoint": args.endpoint,
        "namespace": args.namespace,
        "workspace": args.workspace,
    }
    try:
        client = AuthorityClient(
            args.endpoint,
            args.namespace,
            args.workspace,
            credentials["read"],
            credentials["write"],
            timeout=args.timeout,
        )
        read_status = client.health()
        write_status = client.health(write=True) if credentials["write"] else None
    except (AuthorityClientError, ValueError) as error:
        check.update(state="error", detail=str(error))
        check["action"] = "verify the loopback endpoint, scope and credentials"
        return check
    probe = _authority_probe(read_status, write_status)
    check.update(
        state="ok" if probe["ok"] else "error",
        probe=probe,
        detail="authority scope and credential roles verified",
    )
    if not probe["ok"]:
        check["action"] = "provision a distinct write credential for this scope"
    return check


def run_doctor(args):
    checks = []
    clients = args.client or list(CODING_CLIENTS)
    for client in clients:
        checks.append(
            _client_check(
                client,
                args.config if len(clients) == 1 else None,
                args.probe,
                args.timeout,
            )
        )
    checks.append(_database_check(args.db))
    checks.append(_launcher_check())
    checks.append(_authority_environment_check())
    endpoint = _authority_endpoint_check(args)
    if endpoint:
        checks.append(endpoint)
    ok = not any(check["state"] == "error" for check in checks)
    payload = {
        "ok": ok,
        "action": "doctor",
        "checks": checks,
        "actions": [check["action"] for check in checks if check.get("action")],
    }
    return payload, EXIT_OK if ok else EXIT_FAILED


def _ask(prompt, default=None, choices=None):
    if not sys.stdin.isatty():
        _fail(
            "interactive discovery requires a terminal; pass an explicit subcommand "
            "and flags for noninteractive use"
        )
    suffix = f" [{default}]" if default else ""
    if choices:
        suffix = f" ({'/'.join(choices)}){suffix}"
    while True:
        sys.stderr.write(f"{prompt}{suffix}: ")
        sys.stderr.flush()
        answer = sys.stdin.readline()
        if not answer:
            _fail("interactive input ended; nothing was changed")
        answer = answer.strip() or (default or "")
        if not choices or answer in choices:
            return answer
        sys.stderr.write(f"choose one of: {', '.join(choices)}\n")


def _ask_path(prompt, default=None, required=True):
    while True:
        value = _ask(prompt, default)
        if value:
            path = Path(value).expanduser()
            if not path.is_absolute():
                sys.stderr.write("an absolute path is required\n")
                continue
            return str(path)
        if not required:
            return ""


def _interactive(defaults):
    """Discovery first, then an explicit choice. Never a guessed backend."""
    discovery, _ = run_doctor(defaults)
    sys.stderr.write("Discovered state:\n")
    for check in discovery["checks"]:
        sys.stderr.write(f"  - {check['id']}: {check['state']} ({check['detail']})\n")
    for action in discovery["actions"]:
        sys.stderr.write(f"    next: {action}\n")
    choice = _ask(
        "\nWhat do you want to set up?\n"
        "  1) local SQLite backend for a coding client\n"
        "  2) connect to an existing OpenSearch authority\n"
        "  3) prepare a new self-hosted OpenSearch authority (plan only)\n"
        "  4) diagnostics only\n"
        "  q) quit",
        choices=["1", "2", "3", "4", "q"],
    )
    if choice == "q":
        return {"ok": False, "action": "interactive", "detail": "cancelled"}, EXIT_OK
    if choice == "4":
        return discovery, EXIT_OK if discovery["ok"] else EXIT_FAILED
    if choice == "1":
        namespace = argparse.Namespace(
            client=_ask("Coding client", choices=list(CODING_CLIENTS)),
            config=None,
            db=_ask_path("SQLite database path", str(common.DEFAULT_DB)),
            namespace=_ask("Namespace", defaults.namespace),
            workspace=_ask("Workspace", defaults.workspace),
            probe=True,
            timeout=defaults.timeout,
        )
        return run_local(namespace)
    if choice == "2":
        endpoint = _ask("Authority MCP URL (http://127.0.0.1:<port>/mcp)")
        if not endpoint:
            _fail("an authority endpoint is required; no local fallback exists")
        namespace = argparse.Namespace(
            endpoint=endpoint,
            namespace=_ask("Namespace"),
            workspace=_ask("Workspace"),
            read_token_file=_ask_path("Read token file", required=False),
            write_token_file=_ask_path("Write token file", required=False),
            client="",
            config=None,
            hermes_home=None,
            host_command=None,
            probe=True,
            timeout=defaults.timeout,
        )
        return run_connect(namespace)
    namespace = argparse.Namespace(
        url=_ask("OpenSearch origin URL"),
        index=_ask("Dedicated index name"),
        dimension=int(_ask("Embedding dimension", "768")),
        embedding_url=_ask("Embedding endpoint URL"),
        embedding_model=_ask("Embedding model ID"),
        namespace=_ask("Namespace", defaults.namespace),
        workspace=_ask("Workspace", defaults.workspace),
        auth_mode=_ask(
            "OpenSearch auth mode", "none", ["bearer", "api_key", "basic", "none"]
        ),
        allow_remote="",
        allow_remote_embedding="",
        allow_remote_authority=False,
        ca_file="",
        request_timeout=None,
        env_file=_ask_path("Environment file to write (optional)", required=False),
        force_env_file=False,
        apply_initialization=False,
        initialize_timeout=120,
        port=15301,
    )
    return run_create_authority(namespace)


def _parser():
    parser = argparse.ArgumentParser(
        prog="palimpsest-setup",
        description="Explicit setup for a Palimpsest backend: local SQLite, an existing "
        "OpenSearch authority, a new self-hosted authority, or runtime repair.",
        epilog="An ambiguous or unauthenticated request is refused; this tool never "
        "guesses a backend and never falls back to SQLite.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="never prompt; a missing subcommand or flag is an error",
    )
    sub = parser.add_subparsers(dest="command")

    local = sub.add_parser(
        "local", help="install a local SQLite MCP server for one client"
    )
    local.add_argument("--client", choices=CODING_CLIENTS, required=True)
    local.add_argument("--config", type=Path, help="client configuration file to edit")
    local.add_argument("--db", help="absolute local SQLite path")
    local.add_argument("--namespace", default=common.DEFAULT_NAMESPACE)
    local.add_argument("--workspace", default=common.DEFAULT_WORKSPACE)
    local.add_argument(
        "--probe",
        action="store_true",
        help="launch the configured server and verify MCP initialize/health "
        "(opens the configured database)",
    )

    connect = sub.add_parser("connect", help="verify an existing OpenSearch authority")
    connect.add_argument(
        "--endpoint", help="loopback authority MCP URL, e.g. http://127.0.0.1:15301/mcp"
    )
    connect.add_argument("--namespace", default="")
    connect.add_argument("--workspace", default="")
    connect.add_argument("--read-token-file", type=Path)
    connect.add_argument("--write-token-file", type=Path)
    connect.add_argument(
        "--client",
        choices=HOST_CLIENTS,
        help="also wire this host (never a coding client)",
    )
    connect.add_argument("--config", type=Path)
    connect.add_argument("--hermes-home", type=Path)
    connect.add_argument("--host-command")
    connect.add_argument(
        "--no-hermes-ui",
        action="store_true",
        help="with --client hermes, do not install the dashboard panel and desktop "
        "plugin (installed by default)",
    )
    connect.add_argument(
        "--probe",
        dest="probe",
        action="store_true",
        default=True,
        help="verify the authority scope and credential roles (default)",
    )
    connect.add_argument("--no-probe", dest="probe", action="store_false")

    create = sub.add_parser(
        "create-opensearch",
        help="plan (and only on request initialize) a new self-hosted authority",
    )
    create.add_argument("--url", help="OpenSearch origin, no path")
    create.add_argument("--index", help="new dedicated concrete index name")
    create.add_argument("--dimension", type=int, help="vector dimension for the model")
    create.add_argument("--embedding-url")
    create.add_argument("--embedding-model")
    create.add_argument("--namespace", default=common.DEFAULT_NAMESPACE)
    create.add_argument("--workspace", default=common.DEFAULT_WORKSPACE)
    create.add_argument("--auth-mode", choices=("bearer", "api_key", "basic", "none"))
    create.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a non-loopback OpenSearch origin (the contract still "
        "requires TLS and credentials)",
    )
    create.add_argument("--allow-remote-embedding", action="store_true")
    create.add_argument(
        "--allow-remote-authority",
        action="store_true",
        help="acknowledge initializing an index on a remote cluster",
    )
    create.add_argument("--ca-file")
    create.add_argument("--request-timeout", type=float)
    create.add_argument("--env-file", help="write the non-secret environment file here")
    create.add_argument("--force-env-file", action="store_true")
    create.add_argument(
        "--apply-initialization",
        action="store_true",
        help="run the shipped --initialize-authority step (creates or "
        "verifies the dedicated index; never migrates)",
    )
    create.add_argument("--initialize-timeout", type=float, default=120)
    create.add_argument(
        "--port",
        type=int,
        default=15301,
        help="loopback MCP port for the printed serve command",
    )

    repair = sub.add_parser(
        "repair", help="retarget the owner-managed launcher state to a verified runtime"
    )
    repair.add_argument(
        "--state", required=True, help="absolute launcher state path to retarget"
    )
    repair.add_argument(
        "--rollback",
        action="store_true",
        help="restore the previously recorded launcher target instead",
    )
    repair.add_argument("--no-probe", action="store_true", help=argparse.SUPPRESS)
    repair.add_argument("--timeout", type=float, default=30)

    doctor = sub.add_parser(
        "doctor", help="actionable diagnostics with an opt-in probe"
    )
    doctor.add_argument("--client", action="append", choices=CODING_CLIENTS)
    doctor.add_argument("--config", type=Path)
    doctor.add_argument("--db")
    doctor.add_argument("--namespace", default=common.DEFAULT_NAMESPACE)
    doctor.add_argument("--workspace", default=common.DEFAULT_WORKSPACE)
    doctor.add_argument("--endpoint")
    doctor.add_argument("--read-token-file", type=Path)
    doctor.add_argument("--write-token-file", type=Path)
    doctor.add_argument(
        "--probe",
        action="store_true",
        help="launch each configured MCP server and verify initialize/health",
    )
    for command in (local, connect, doctor):
        command.add_argument("--timeout", type=float, default=15)
    return parser


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command is None:
        if args.non_interactive or not sys.stdin.isatty():
            _emit(
                {
                    "ok": False,
                    "action": "select",
                    "error": "an explicit subcommand is required; this tool never guesses a "
                    "backend (local, connect, create-opensearch, repair, doctor)",
                }
            )
            return EXIT_USAGE
        args = argparse.Namespace(
            non_interactive=False,
            command=None,
            namespace=common.DEFAULT_NAMESPACE,
            workspace=common.DEFAULT_WORKSPACE,
            db=None,
            endpoint=None,
            client=None,
            config=None,
            read_token_file=None,
            write_token_file=None,
            probe=False,
            timeout=15,
        )
        try:
            payload, code = _interactive(args)
        except SetupError as error:
            _emit({"ok": False, "action": "interactive", "error": str(error)})
            return EXIT_USAGE
        _emit(payload)
        return code
    handlers = {
        "local": run_local,
        "connect": run_connect,
        "create-opensearch": run_create_authority,
        "repair": run_repair,
        "doctor": run_doctor,
    }
    try:
        payload, code = handlers[args.command](args)
    except SetupError as error:
        _emit({"ok": False, "action": args.command, "error": str(error)})
        return EXIT_USAGE
    except (ValueError, RuntimeError, OSError) as error:
        _emit({"ok": False, "action": args.command, "error": f"refused: {error}"})
        return EXIT_FAILED
    _emit(payload)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
