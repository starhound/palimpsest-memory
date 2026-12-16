#!/usr/bin/env python3
"""Privilege-dropped helper for the protected-deployment isolation CI job.

The root orchestrator stages this file into a readable synthetic code root and
runs it under a temporary OS identity.  It only performs work for that
identity: it never creates, removes or changes OS accounts or file modes.
Commands read their JSON configuration from stdin and print one JSON object
to stdout.
"""
import hashlib
import http.client
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

AGENT = "isolation-agent"
REVIEWER = "isolation-reviewer"
BROKER = "isolation-broker"
READER = "isolation-agent-reader"
DEPLOYMENT = "protected-deployment-isolation"


def _config():
    return json.loads(sys.stdin.read())


def _emit(payload):
    print(json.dumps(payload, sort_keys=True))


def _rpc(endpoint, token, tool, arguments):
    host_port = endpoint.split("://", 1)[1].split("/", 1)[0]
    host, port = host_port.split(":", 1)
    connection = http.client.HTTPConnection(host, int(port), timeout=15)
    try:
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        })
        connection.request("POST", "/mcp", body, {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        })
        response = connection.getresponse()
        raw = response.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw
        return response.status, payload
    finally:
        connection.close()


def command_bootstrap():
    config = _config()
    from palimpsest.service import Service
    from palimpsest.store import Store

    service = Service(
        Store(config["db"], config["namespace"], config["workspace"]),
        require_principal=True,
        protected_review=True,
    )
    registry = service.security
    records = {
        "agent": registry.provision_protected(
            AGENT, DEPLOYMENT, config["workspace"], "proposal_submit",
            token=config["tokens"]["agent"]),
        "reader": registry.provision(
            READER, DEPLOYMENT, config["workspace"], role="agent",
            token=config["tokens"]["reader"]),
        "reviewer": registry.provision_protected(
            REVIEWER, DEPLOYMENT, config["workspace"], "proposal_review",
            token=config["tokens"]["reviewer"]),
        "broker": registry.provision(
            BROKER, DEPLOYMENT, config["workspace"], role="admin",
            token=config["tokens"]["broker"]),
    }
    _emit({
        "euid": os.geteuid(),
        "records": {
            name: {
                "principal_id": record["principal_id"],
                "credential_id": record["credential_id"],
                "role": record["role"],
                "capability": record.get("capability"),
            }
            for name, record in records.items()
        },
    })


def command_revoke_grant():
    config = _config()
    from palimpsest.service import Service
    from palimpsest.store import Store

    service = Service(
        Store(config["db"], config["namespace"], config["workspace"]),
        require_principal=True,
        protected_review=True,
    )
    revoked = service.security.revoke_capability(
        config["principal_id"], "proposal_review",
        namespace=config["namespace"], workspace=config["workspace"])
    _emit({"euid": os.geteuid(), "revoked": revoked})


def command_rpc():
    config = _config()
    with open(config["token_file"], "r", encoding="utf-8") as stream:
        token = stream.read().strip()
    status, payload = _rpc(
        config["endpoint"], token, config["tool"], config["arguments"])
    _emit({
        "euid": os.geteuid(),
        "status": status,
        "response": payload,
        "token_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(),
    })


def command_wal_keeper():
    config = _config()
    connection = sqlite3.connect(config["db"], timeout=30, isolation_level=None)
    try:
        mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise RuntimeError(f"could not enable WAL journal mode: {mode!r}")
        # A read/write statement after the mode switch instantiates the
        # WAL/SHM sidecars while this connection stays open.
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        for path in (config["db"], str(config["db"]) + "-wal", str(config["db"]) + "-shm"):
            if Path(path).exists():
                os.chmod(path, 0o600)
        # Keep one live connection open so SQLite retains -wal and -shm
        # sidecars for the agent isolation probes.
        print(json.dumps({"euid": os.geteuid(), "journal_mode": mode}), flush=True)
        while True:
            time.sleep(3600)
    finally:
        connection.close()


def _probe_write_open(path):
    try:
        descriptor = os.open(str(path), os.O_WRONLY | os.O_APPEND)
    except PermissionError:
        return True, "PermissionError"
    except FileNotFoundError:
        return False, "missing"
    except OSError as exc:
        return False, f"{type(exc).__name__}:{exc.errno}"
    os.close(descriptor)
    return False, "write-open-succeeded"


def _probe_directory_create(directory):
    probe = Path(directory) / f".isolation-write-probe-{os.getpid()}"
    try:
        descriptor = os.open(str(probe), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except PermissionError:
        return True, "PermissionError"
    except FileNotFoundError:
        return False, "missing"
    except OSError as exc:
        return False, f"{type(exc).__name__}:{exc.errno}"
    os.close(descriptor)
    try:
        probe.unlink()
    except OSError:
        pass
    return False, "directory-create-succeeded"


def _probe_read_file(path):
    try:
        with open(path, "rb") as stream:
            stream.read(1)
    except PermissionError:
        return True, "PermissionError"
    except FileNotFoundError:
        return False, "missing"
    except OSError as exc:
        return False, f"{type(exc).__name__}:{exc.errno}"
    return False, "read-succeeded"


def _probe_directory_list(directory):
    try:
        os.listdir(directory)
    except PermissionError:
        return True, "PermissionError"
    except FileNotFoundError:
        return False, "missing"
    except OSError as exc:
        return False, f"{type(exc).__name__}:{exc.errno}"
    return False, "directory-list-succeeded"


def _probe_sqlite_write(database):
    try:
        connection = sqlite3.connect(
            f"file:{database}?mode=rw", uri=True, timeout=2)
    except sqlite3.Error as exc:
        message = str(exc).lower()
        if any(token in message for token in (
                "unable to open", "readonly", "permission", "not a database")):
            return True, f"sqlite3.Error:{exc}"
        return False, f"unexpected sqlite3.Error:{exc}"
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.rollback()
    except sqlite3.Error as exc:
        message = str(exc).lower()
        if any(token in message for token in (
                "readonly", "read-only", "permission", "unable to open")):
            return True, f"sqlite3.Error:{exc}"
        return False, f"unexpected sqlite3.Error:{exc}"
    finally:
        connection.close()
    return False, "sqlite-write-transaction-succeeded"


def command_probe_agent():
    config = _config()
    checks = []

    def record(name, path, outcome):
        denied, detail = outcome
        checks.append({
            "name": name, "path": str(path),
            "denied": bool(denied), "detail": detail,
        })

    record("authority-parent-directory-write",
           config["authority_dir"], _probe_directory_create(config["authority_dir"]))
    record("database-file-write",
           config["db"], _probe_write_open(config["db"]))
    record("wal-file-write",
           config["wal"], _probe_write_open(config["wal"]))
    record("shm-file-write",
           config["shm"], _probe_write_open(config["shm"]))
    record("database-sqlite-write",
           config["db"], _probe_sqlite_write(config["db"]))
    record("reviewer-credential-read",
           config["reviewer_token_file"], _probe_read_file(config["reviewer_token_file"]))
    record("broker-credential-read",
           config["broker_token_file"], _probe_read_file(config["broker_token_file"]))
    record("reviewer-credential-directory-list",
           config["reviewer_credential_dir"],
           _probe_directory_list(config["reviewer_credential_dir"]))
    violations = [
        f"{check['name']} was not denied ({check['detail']}): {check['path']}"
        for check in checks if not check["denied"]
    ]
    _emit({"euid": os.geteuid(), "checks": checks, "violations": violations})


COMMANDS = {
    "bootstrap": command_bootstrap,
    "revoke-grant": command_revoke_grant,
    "rpc": command_rpc,
    "wal-keeper": command_wal_keeper,
    "probe-agent": command_probe_agent,
}


def main():
    os.umask(0o077)
    try:
        command = sys.argv[1]
    except IndexError:
        print("usage: helper.py <bootstrap|revoke-grant|rpc|wal-keeper|probe-agent>",
              file=sys.stderr)
        return 2
    handler = COMMANDS.get(command)
    if handler is None:
        print(f"unknown helper command: {command}", file=sys.stderr)
        return 2
    handler()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
