#!/usr/bin/env python3
"""Protected-deployment isolation acceptance for the SQLite MCP authority.

This script is the positive acceptance gate for the supported two-identity
deployment layout.  It builds synthetic temporary agent and reviewer OS
identities inside a disposable Unix runner (it requires root and is intended
for ubuntu-latest CI), then proves that the supported layout works.  It does
not assert that any host is configured that way.

All state is synthetic: a disposable SQLite authority database, disposable
credential files, and two temporary OS accounts that are removed again.  No
production data, host configuration, or developer machine accounts are
touched.  Teardown runs in ``finally`` and verifies that both identities, the
temporary groups, every synthetic file and every synthetic process are gone.
The caller can also pass ``--state FILE`` so an outer shell ``trap`` can call
``--cleanup FILE`` after an unexpected exit.
"""
from __future__ import annotations

import argparse
import grp
import hashlib
import http.client
import json
import os
import pwd
import secrets
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "protected_deployment_isolation_helper.py"
NAMESPACE = "isolation/local"
WORKSPACE = "protected-deployment-isolation"
AGENT_AGENT_NAME = "isolation-agent"
REVIEWER_AGENT_NAME = "isolation-reviewer"
DEPLOYMENT = "protected-deployment-isolation"
SOURCE_PACKAGES = ("palimpsest", "adapters", "contracts")


class IsolationInterrupted(Exception):
    pass


def _signal_interrupt(signum, _frame):
    raise IsolationInterrupted(f"interrupted by signal {signum}")


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run(command, *, timeout=120, check=True):
    completed = subprocess.run(
        command, capture_output=True, text=True, timeout=timeout, check=False,
        env={"HOME": "/root",
             "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
             "LANG": "C.UTF-8"},
    )
    if check and completed.returncode:
        raise RuntimeError(
            f"command failed ({completed.returncode}): {command!r}\n"
            f"stdout: {completed.stdout[-2000:]}\nstderr: {completed.stderr[-2000:]}")
    return completed


def _role_env(code_root, home, temporary):
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "PYTHONPATH": str(code_root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _setpriv_prefix(uid, gid):
    return ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--"]


def _run_as(uid, gid, command, *, env, input_text=None, timeout=120):
    completed = subprocess.run(
        _setpriv_prefix(uid, gid) + [str(part) for part in command],
        input=input_text, capture_output=True, text=True, timeout=timeout,
        check=False, env=env, cwd="/",
    )
    if completed.returncode:
        raise RuntimeError(
            f"identity uid={uid} command exited {completed.returncode}: {command!r}\n"
            f"stdout: {completed.stdout[-3000:]}\nstderr: {completed.stderr[-3000:]}")
    return completed.stdout


def _json_stdout(stdout):
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("helper produced no JSON output")
    try:
        return json.loads(lines[-1])
    except ValueError as exc:
        raise RuntimeError(f"helper output was not JSON: {stdout[-3000:]}") from exc


def _write_state(state_file, state):
    if state_file is None:
        return
    parent = state_file.parent
    parent.mkdir(parents=True, exist_ok=True)
    temporary = parent / (state_file.name + f".tmp-{os.getpid()}")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True),
                         encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, state_file)


def _stage_source(code_root):
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    for package in SOURCE_PACKAGES:
        shutil.copytree(ROOT / package, code_root / package, ignore=ignore)
    shutil.copy2(HELPER, code_root / HELPER.name)
    for directory, subdirectories, files in os.walk(code_root):
        os.chmod(directory, 0o755)
        for name in subdirectories:
            os.chmod(os.path.join(directory, name), 0o755)
        for name in files:
            os.chmod(os.path.join(directory, name), 0o644)


def _create_identity(state, state_file, kind, group_name, user_name):
    _run(["groupadd", group_name])
    try:
        group = grp.getgrnam(group_name)
    except KeyError as exc:
        raise RuntimeError(f"new group {group_name!r} not visible") from exc
    state["groups"].append({"name": group_name, "gid": group.gr_gid})
    _write_state(state_file, state)

    _run(["useradd", "--gid", group_name, "--no-create-home",
          "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin",
          user_name])
    try:
        user = pwd.getpwnam(user_name)
    except KeyError as exc:
        raise RuntimeError(f"new user {user_name!r} not visible") from exc
    record = {"name": user_name, "uid": user.pw_uid, "gid": user.pw_gid,
              "kind": kind}
    state["users"].append(record)
    state["uids"].append(user.pw_uid)
    _write_state(state_file, state)
    return record


def _write_secret(path, token, uid, gid):
    path.write_text(token + "\n", encoding="utf-8")
    os.chown(path, uid, gid)
    os.chmod(path, 0o600)


def _assert_owner_mode(path, uid, mode):
    info = path.stat()
    _require(info.st_uid == uid,
             f"{path} owner uid is {info.st_uid}, expected {uid}")
    actual = stat.S_IMODE(info.st_mode)
    _require(actual == mode,
             f"{path} mode is {oct(actual)}, expected {oct(mode)}")


def _http_ready(process, port, log_path):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                f"authority exited before readiness ({process.returncode}):\n"
                + _log_tail(log_path))
        connection = None
        try:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            body = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "memory_health", "arguments": {}},
            })
            connection.request("POST", "/mcp", body, {
                "Authorization": "Bearer readiness-invalid-token",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            })
            response = connection.getresponse()
            response.read()
            if response.status in (401, 403):
                return
        except OSError:
            pass
        finally:
            if connection is not None:
                connection.close()
        time.sleep(0.1)
    raise TimeoutError("authority did not become ready in 30 seconds\n"
                       + _log_tail(log_path))


def _log_tail(path, limit=4000):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "(authority log unavailable)"
    return text[-limit:]


def _stop_process(process):
    if process is None:
        return
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    for stream in (process.stdin, process.stdout, process.stderr):
        try:
            if stream is not None:
                stream.close()
        except OSError:
            pass


def _processes_for_uids(uids):
    targets = {int(uid) for uid in uids}
    found = []
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            text = (entry / "status").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        state = None
        process_uids = []
        for line in text.splitlines():
            if line.startswith("State:"):
                state = line.split(":", 1)[1].strip()
            elif line.startswith("Uid:"):
                process_uids = [int(value) for value in line.split(":", 1)[1].split()]
        if state and state.startswith("Z"):
            continue
        if targets.intersection(process_uids):
            found.append(int(entry.name))
    return sorted(found)


def _kill_uids(uids):
    if not uids:
        return []
    for _ in range(50):
        pids = _processes_for_uids(uids)
        if not pids:
            return []
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.1)
    return _processes_for_uids(uids)


def _cleanup_state_path(path):
    if path is None or not path.exists():
        return
    path.unlink()


def _perform_cleanup(state, processes=()):
    """Remove every synthetic resource and verify that nothing remains."""
    errors = []
    removed_users = []
    removed_groups = []
    root_dir_raw = state.get("root_dir")
    root_dir = Path(root_dir_raw) if root_dir_raw else None

    for process in processes:
        _stop_process(process)

    users = list(state.get("users", []))
    groups = list(state.get("groups", []))
    uids = [user["uid"] for user in users if isinstance(user.get("uid"), int)]

    leftover = _kill_uids(uids)
    if leftover:
        errors.append(f"synthetic processes remain after kill: {leftover}")

    if root_dir is not None:
        allowed = (root_dir.parent == Path("/tmp")
                   and root_dir.name.startswith("palimpsest-isolation-"))
        if not allowed:
            errors.append(f"refusing unsafe synthetic root path: {root_dir}")
        elif root_dir.is_symlink():
            errors.append(f"synthetic root is a symlink: {root_dir}")
        elif root_dir.exists():
            try:
                shutil.rmtree(root_dir)
            except OSError as exc:
                errors.append(f"could not remove synthetic root {root_dir}: {exc}")
        if root_dir.exists() or root_dir.is_symlink():
            errors.append(f"synthetic root still exists: {root_dir}")

    for user in users:
        name = user.get("name", "")
        uid = user.get("uid")
        if not name.startswith("pal-iso-"):
            errors.append(f"refusing unsafe synthetic user name: {name!r}")
            continue
        try:
            existing = pwd.getpwnam(name)
        except KeyError:
            removed_users.append(name)
            continue
        if existing.pw_uid != uid:
            errors.append(f"user {name!r} uid changed; refusing to delete")
            continue
        _run(["userdel", name], check=False)
        try:
            pwd.getpwnam(name)
        except KeyError:
            removed_users.append(name)
        else:
            _run(["userdel", "-f", name], check=False)
            try:
                pwd.getpwnam(name)
            except KeyError:
                removed_users.append(name)
            else:
                errors.append(f"temporary user still present: {name}")

    for group in groups:
        name = group.get("name", "")
        gid = group.get("gid")
        if not name.startswith("pal-iso-"):
            errors.append(f"refusing unsafe synthetic group name: {name!r}")
            continue
        try:
            existing = grp.getgrnam(name)
        except KeyError:
            removed_groups.append(name)
            continue
        if existing.gr_gid != gid:
            errors.append(f"group {name!r} gid changed; refusing to delete")
            continue
        _run(["groupdel", name], check=False)
        try:
            grp.getgrnam(name)
        except KeyError:
            removed_groups.append(name)
        else:
            errors.append(f"temporary group still present: {name}")

    for path in state.get("paths", []):
        if os.path.lexists(path):
            errors.append(f"synthetic path still exists: {path}")

    leftover = _kill_uids(uids)
    if leftover:
        errors.append(f"synthetic processes remain after teardown: {leftover}")
    for user in users:
        try:
            pwd.getpwnam(user.get("name", ""))
        except KeyError:
            continue
        errors.append(f"temporary identity remains: {user.get('name')}")
    for group in groups:
        try:
            grp.getgrnam(group.get("name", ""))
        except KeyError:
            continue
        errors.append(f"temporary group remains: {group.get('name')}")

    return errors, {
        "users_removed": removed_users,
        "groups_removed": removed_groups,
        "processes_remaining": leftover,
        "root_removed": bool(root_dir is not None and not root_dir.exists()),
        "verified": not errors,
    }


def _tail_log(path, limit=4000):
    return _log_tail(path, limit)


def _approval_args(preview, digest, **extra):
    arguments = {
        "id": preview["candidate_id"],
        "confirmed_content_sha256": digest,
        "review_envelope_sha256": preview["review_envelope_sha256"],
        "expected_revision": preview["revision"],
    }
    arguments.update(extra)
    return arguments


def _rejection_args(preview, reason):
    return {
        "id": preview["candidate_id"],
        "error": reason,
        "review_envelope_sha256": preview["review_envelope_sha256"],
        "expected_revision": preview["revision"],
    }


def _database_counts(database):
    connection = sqlite3.connect(
        f"file:{database}?mode=ro", uri=True, timeout=10)
    try:
        def count(table):
            return connection.execute(
                f'SELECT count(*) FROM "{table}"').fetchone()[0]

        return {
            "memories": count("memories"),
            "promotions": count("promotion_events"),
            "review_events": count("candidate_review_events"),
        }
    finally:
        connection.close()


def execute(state, state_file, result, processes):
    if os.geteuid() != 0:
        raise SystemExit(
            "protected-deployment-isolation must run as root inside the "
            "disposable runner (never on a developer host)")

    python = os.environ.get("PALIMPSEST_ISOLATION_PYTHON") or sys.executable
    python = str(Path(python))
    token_suffix = secrets.token_hex(4)
    root_dir = Path(tempfile.mkdtemp(prefix="palimpsest-isolation-", dir="/tmp"))
    os.chmod(root_dir, 0o755)
    state["root_dir"] = str(root_dir)
    state["paths"].append(str(root_dir))
    _write_state(state_file, state)

    agent_name = f"pal-iso-a-{token_suffix}"
    reviewer_name = f"pal-iso-r-{token_suffix}"
    agent = _create_identity(state, state_file, "agent", agent_name, agent_name)
    reviewer = _create_identity(state, state_file, "reviewer", reviewer_name,
                                reviewer_name)
    _require(agent["uid"] != reviewer["uid"],
             "temporary agent and reviewer share one OS identity")

    code_root = root_dir / "code"
    code_root.mkdir(mode=0o755)
    _stage_source(code_root)
    submit_helper = code_root / HELPER.name

    authority_dir = root_dir / "authority"
    authority_dir.mkdir(mode=0o700)
    os.chown(authority_dir, reviewer["uid"], reviewer["gid"])
    database = authority_dir / "authority.sqlite3"
    wal = Path(str(database) + "-wal")
    shm = Path(str(database) + "-shm")

    credentials_root = root_dir / "credentials"
    credentials_root.mkdir(mode=0o755)
    reviewer_credentials = credentials_root / "reviewer"
    reviewer_credentials.mkdir(mode=0o700)
    os.chown(reviewer_credentials, reviewer["uid"], reviewer["gid"])
    agent_credentials = credentials_root / "agent"
    agent_credentials.mkdir(mode=0o700)
    os.chown(agent_credentials, agent["uid"], agent["gid"])

    agent_token_file = agent_credentials / "agent.token"
    reader_token_file = agent_credentials / "reader.token"
    reviewer_token_file = reviewer_credentials / "reviewer.token"
    broker_token_file = reviewer_credentials / "broker.token"

    homes_root = root_dir / "home"
    homes_root.mkdir(mode=0o755)
    agent_home = homes_root / "agent"
    reviewer_home = homes_root / "reviewer"
    for directory, owner in ((agent_home, agent), (reviewer_home, reviewer)):
        directory.mkdir(mode=0o700)
        os.chown(directory, owner["uid"], owner["gid"])
    temporary_root = root_dir / "tmp"
    temporary_root.mkdir(mode=0o755)
    agent_tmp = temporary_root / "agent"
    reviewer_tmp = temporary_root / "reviewer"
    for directory, owner in ((agent_tmp, agent), (reviewer_tmp, reviewer)):
        directory.mkdir(mode=0o700)
        os.chown(directory, owner["uid"], owner["gid"])

    log_path = root_dir / "authority.log"
    log_path.write_text("", encoding="utf-8")
    os.chmod(log_path, 0o600)

    state["paths"].extend([
        str(database), str(wal), str(shm),
        str(agent_token_file), str(reader_token_file),
        str(reviewer_token_file), str(broker_token_file),
        str(log_path),
    ])
    _write_state(state_file, state)

    agent_env = _role_env(code_root, agent_home, agent_tmp)
    reviewer_env = _role_env(code_root, reviewer_home, reviewer_tmp)

    agent_probe_python = _json_stdout(_run_as(
        agent["uid"], agent["gid"],
        [python, "-c",
         "import json, sys, mcp, starlette, uvicorn; "
         "print(json.dumps({'executable': sys.executable}))"],
        env=agent_env, timeout=60))
    _require(agent_probe_python.get("executable"),
             "temporary agent identity could not execute Python with the MCP stack")
    reviewer_probe = _json_stdout(_run_as(
        reviewer["uid"], reviewer["gid"],
        [python, "-c",
         "import json, sys, mcp, starlette, uvicorn, palimpsest.service; "
         "print(json.dumps({'executable': sys.executable}))"],
        env=reviewer_env, timeout=60))
    _require(reviewer_probe.get("executable"),
             "temporary reviewer identity could not import the authority")

    tokens = {
        "agent": secrets.token_urlsafe(32),
        "reader": secrets.token_urlsafe(32),
        "reviewer": secrets.token_urlsafe(32),
        "broker": secrets.token_urlsafe(32),
    }
    bootstrap = _json_stdout(_run_as(
        reviewer["uid"], reviewer["gid"],
        [python, str(submit_helper), "bootstrap"],
        env=reviewer_env,
        input_text=json.dumps({
            "db": str(database), "namespace": NAMESPACE,
            "workspace": WORKSPACE, "tokens": tokens,
        }),
        timeout=120,
    ))
    _require(bootstrap["euid"] == reviewer["uid"],
             f"bootstrap ran as uid {bootstrap['euid']}, expected {reviewer['uid']}")
    records = bootstrap["records"]
    _require(records["agent"]["capability"] == "proposal_submit",
             f"agent capability drift: {records['agent']}")
    _require(records["reviewer"]["capability"] == "proposal_review",
             f"reviewer capability drift: {records['reviewer']}")
    _require(records["broker"]["role"] == "admin",
             f"broker role drift: {records['broker']}")

    _write_secret(agent_token_file, tokens["agent"], agent["uid"], agent["gid"])
    _write_secret(reader_token_file, tokens["reader"], agent["uid"], agent["gid"])
    _write_secret(reviewer_token_file, tokens["reviewer"],
                  reviewer["uid"], reviewer["gid"])
    _write_secret(broker_token_file, tokens["broker"],
                  reviewer["uid"], reviewer["gid"])
    os.chmod(authority_dir, 0o700)
    os.chown(authority_dir, reviewer["uid"], reviewer["gid"])
    _require(database.exists(), "bootstrap did not create the authority database")
    os.chown(database, reviewer["uid"], reviewer["gid"])
    os.chmod(database, 0o600)

    keeper = subprocess.Popen(
        _setpriv_prefix(reviewer["uid"], reviewer["gid"])
        + [python, str(submit_helper), "wal-keeper"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=reviewer_env, cwd="/", start_new_session=True,
    )
    processes.append(keeper)
    _require(keeper.stdin is not None and keeper.stdout is not None
             and keeper.stderr is not None, "keeper pipes were not created")
    keeper.stdin.write(json.dumps({"db": str(database)}))
    keeper.stdin.flush()
    keeper.stdin.close()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if keeper.poll() is not None:
            detail = keeper.stderr.read()
            raise RuntimeError(f"WAL keeper exited early: {detail[-3000:]}")
        if wal.exists() and shm.exists():
            break
        time.sleep(0.1)
    else:
        raise TimeoutError("SQLite -wal/-shm sidecars were not created")
    ready_line = keeper.stdout.readline()
    _require(ready_line.strip(), "WAL keeper emitted no readiness line")

    _require(database.exists(), "authority database is absent")
    _require(wal.exists(), "SQLite -wal sidecar is absent")
    _require(shm.exists(), "SQLite -shm sidecar is absent")

    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}/mcp"
    authority_log = open(log_path, "ab")
    try:
        authority = subprocess.Popen(
            _setpriv_prefix(reviewer["uid"], reviewer["gid"])
            + [python, "-m", "adapters.palimpsest_mcp_http",
               "--db", str(database), "--namespace", NAMESPACE,
               "--workspace", WORKSPACE, "--host", "127.0.0.1",
               "--port", str(port), "--protected-review"],
            stdin=subprocess.DEVNULL, stdout=authority_log,
            stderr=subprocess.STDOUT, env=reviewer_env, cwd="/",
            start_new_session=True,
        )
        processes.append(authority)
    finally:
        authority_log.close()
    _http_ready(authority, port, log_path)

    # Supported layout: the reviewer identity owns the 0700 authority root,
    # database/sidecars and reviewer credentials with 0600 modes; the agent
    # identity owns only its own credential directory.
    _assert_owner_mode(authority_dir, reviewer["uid"], 0o700)
    _assert_owner_mode(database, reviewer["uid"], 0o600)
    _assert_owner_mode(wal, reviewer["uid"], 0o600)
    _assert_owner_mode(shm, reviewer["uid"], 0o600)
    _assert_owner_mode(reviewer_credentials, reviewer["uid"], 0o700)
    _assert_owner_mode(reviewer_token_file, reviewer["uid"], 0o600)
    _assert_owner_mode(broker_token_file, reviewer["uid"], 0o600)
    _assert_owner_mode(agent_credentials, agent["uid"], 0o700)
    _assert_owner_mode(agent_token_file, agent["uid"], 0o600)
    _assert_owner_mode(reader_token_file, agent["uid"], 0o600)

    agent_probe = _json_stdout(_run_as(
        agent["uid"], agent["gid"],
        [python, str(submit_helper), "probe-agent"],
        env=agent_env,
        input_text=json.dumps({
            "authority_dir": str(authority_dir), "db": str(database),
            "wal": str(wal), "shm": str(shm),
            "reviewer_credential_dir": str(reviewer_credentials),
            "reviewer_token_file": str(reviewer_token_file),
            "broker_token_file": str(broker_token_file),
        }),
        timeout=60,
    ))
    _require(agent_probe["euid"] == agent["uid"],
             f"isolation probe ran as uid {agent_probe['euid']}")
    _require(not agent_probe["violations"],
             "agent OS isolation violations: " + " | ".join(agent_probe["violations"]))
    checks_by_name = {row["name"]: row for row in agent_probe["checks"]}
    for required_check in (
            "authority-parent-directory-write", "database-file-write",
            "wal-file-write", "shm-file-write", "database-sqlite-write",
            "reviewer-credential-read", "broker-credential-read",
            "reviewer-credential-directory-list"):
        _require(required_check in checks_by_name
                 and checks_by_name[required_check]["denied"],
                 f"missing or unproven isolation check: {required_check}")
    result["checks"]["agent_os_isolation"] = {
        "euid": agent_probe["euid"],
        "all_denied": True,
        "checks": [row["name"] for row in agent_probe["checks"]],
    }

    def rpc(uid, env, token_file, tool, arguments):
        output = _json_stdout(_run_as(
            uid, agent["gid"] if uid == agent["uid"] else reviewer["gid"],
            [python, str(submit_helper), "rpc"],
            env=env, timeout=60,
            input_text=json.dumps({
                "endpoint": endpoint, "token_file": str(token_file),
                "tool": tool, "arguments": arguments,
            }),
        ))
        _require(output["euid"] == uid,
                 f"{tool} ran as uid {output['euid']}, expected {uid}")
        return output["status"], output["response"]

    def call_ok(uid, env, token_file, tool, arguments):
        status, response = rpc(uid, env, token_file, tool, arguments)
        _require(status == 200, f"{tool}: HTTP {status}: {response}")
        result_body = response.get("result", {})
        _require(not result_body.get("isError"), f"{tool}: {response}")
        content = result_body.get("content", [])
        _require(content and content[0].get("text") is not None,
                 f"{tool}: missing content: {response}")
        return json.loads(content[0]["text"])

    def call_error(uid, env, token_file, tool, arguments, code):
        status, response = rpc(uid, env, token_file, tool, arguments)
        _require(status == 200, f"{tool}: HTTP {status}: {response}")
        result_body = response.get("result", {})
        _require(result_body.get("isError"), f"{tool}: expected error: {response}")
        expected = json.dumps({"error": code}, separators=(",", ":"))
        actual = result_body["content"][0]["text"]
        _require(actual == expected,
                 f"{tool}: expected {expected}, got {actual} ({response})")
        return response

    agent_uid, reviewer_uid = agent["uid"], reviewer["uid"]

    phrase_a = f"Protected isolation marker Kestrel-{token_suffix}."
    text_a = (f"The supported two-identity deployment fact is {phrase_a} "
              "It becomes durable only after exact reviewer approval.")
    proposed_a = call_ok(
        agent_uid, agent_env, agent_token_file, "candidate_propose_batch",
        {"content": text_a, "source": "probe:isolation",
         "facts": [text_a], "category": "general", "session": "isolation"})
    candidate_a = proposed_a["candidates"][0]
    candidate_a_id = candidate_a["id"]
    digest_a = hashlib.sha256(text_a.encode("utf-8")).hexdigest()
    _require(candidate_a.get("content") == text_a,
             f"proposal content mismatch: {candidate_a}")
    status_a = call_ok(
        agent_uid, agent_env, agent_token_file, "semantic_candidate_inspect",
        {"id": candidate_a_id})
    _require(status_a.get("status") == "pending",
             f"new proposal is not pending: {status_a}")

    preview_a = call_ok(
        reviewer_uid, reviewer_env, reviewer_token_file,
        "candidate_review_preview", {"id": candidate_a_id})
    _require(preview_a.get("candidate_id") == candidate_a_id,
             f"preview candidate id mismatch: {preview_a}")
    _require(preview_a.get("statement_sha256") == digest_a,
             f"preview statement digest mismatch: {preview_a}")
    _require(preview_a.get("namespace") == NAMESPACE
             and preview_a.get("workspace") == WORKSPACE,
             f"preview scope mismatch: {preview_a}")
    _require(preview_a.get("review_envelope_sha256")
             and preview_a.get("revision"),
             f"preview envelope missing digest/revision: {preview_a}")

    # The agent's own credential must be denied approval even when it presents
    # the exact current preview envelope.
    approval_a = _approval_args(preview_a, digest_a)
    call_error(agent_uid, agent_env, agent_token_file,
               "candidate_review_approve", approval_a, "request_denied")
    still_pending = call_ok(
        agent_uid, agent_env, agent_token_file, "semantic_candidate_inspect",
        {"id": candidate_a_id})
    _require(still_pending.get("status") == "pending",
             f"agent credential approval mutated proposal: {still_pending}")
    result["checks"]["agent_credential_approval_denied"] = {
        "error": "request_denied",
    }

    approval = call_ok(
        reviewer_uid, reviewer_env, reviewer_token_file,
        "candidate_review_approve",
        dict(approval_a, request_id="isolation-approve-once"))
    _require(approval.get("status") == "approved",
             f"reviewer approval failed: {approval}")
    _require(approval.get("replayed") is False,
             f"first approval must not report replay: {approval}")
    memory_id = approval.get("memory_id")
    _require(memory_id, f"approval returned no memory id: {approval}")
    event = approval.get("review_event", {})
    _require(event.get("actor") == [
        "principal", REVIEWER_AGENT_NAME, DEPLOYMENT, WORKSPACE],
        f"review event actor drift: {event}")

    found = call_ok(
        agent_uid, agent_env, reader_token_file, "memory_search",
        {"query": phrase_a, "limit": 5, "prefetch": False})
    _require([row.get("content") for row in found.get("results", [])] == [text_a],
             f"approved memory is not searchable as expected: {found}")
    result["checks"]["reviewer_exact_approval_searchable"] = {
        "status": approval["status"], "memory_id": memory_id,
    }

    repeat = call_ok(
        reviewer_uid, reviewer_env, reviewer_token_file,
        "candidate_review_approve", approval_a)
    _require(repeat.get("memory_id") == memory_id,
             f"second approval created a different memory: {repeat}")
    _require(repeat.get("replayed") is True,
             f"second approval did not follow replay contract: {repeat}")
    retry = call_ok(
        reviewer_uid, reviewer_env, reviewer_token_file,
        "candidate_review_approve",
        dict(approval_a, request_id="isolation-approve-once"))
    _require(retry.get("memory_id") == memory_id,
             f"exact retry changed memory id: {retry}")
    _require(retry.get("replayed") is False,
             f"exact retry was not served from the cached response: {retry}")
    counts = _database_counts(database)
    _require(counts == {"memories": 1, "promotions": 1, "review_events": 1},
             f"second approval created durable state: {counts}")
    result["checks"]["second_approval_no_duplicate"] = counts

    # A second pending proposal exercises revocation after preview.
    phrase_b = f"Protected isolation revocation marker Osprey-{token_suffix}."
    text_b = (f"This proposal must remain pending after reviewer revocation: "
              f"{phrase_b}")
    proposed_b = call_ok(
        agent_uid, agent_env, agent_token_file, "candidate_propose_batch",
        {"content": text_b, "source": "probe:isolation:revocation",
         "facts": [text_b], "category": "general", "session": "isolation"})
    candidate_b_id = proposed_b["candidates"][0]["id"]
    digest_b = hashlib.sha256(text_b.encode("utf-8")).hexdigest()
    preview_b = call_ok(
        reviewer_uid, reviewer_env, reviewer_token_file,
        "candidate_review_preview", {"id": candidate_b_id})
    _require(preview_b.get("statement_sha256") == digest_b,
             f"second preview digest mismatch: {preview_b}")

    revocation = _json_stdout(_run_as(
        reviewer_uid, reviewer["gid"],
        [python, str(submit_helper), "revoke-grant"],
        env=reviewer_env,
        input_text=json.dumps({
            "db": str(database), "namespace": NAMESPACE,
            "workspace": WORKSPACE,
            "principal_id": records["reviewer"]["principal_id"],
        }),
        timeout=60,
    ))
    _require(revocation["euid"] == reviewer_uid,
             f"revocation ran as uid {revocation['euid']}")
    _require(revocation["revoked"].get("revoked") is True
             and revocation["revoked"].get("capability") == "proposal_review",
             f"reviewer grant revocation failed: {revocation}")

    call_error(reviewer_uid, reviewer_env, reviewer_token_file,
               "candidate_review_approve", _approval_args(preview_b, digest_b),
               "request_denied")
    call_error(reviewer_uid, reviewer_env, reviewer_token_file,
               "semantic_candidate_reject",
               _rejection_args(preview_b, "revoked reviewer must not decide"),
               "request_denied")
    call_error(reviewer_uid, reviewer_env, reviewer_token_file,
               "candidate_review_preview", {"id": candidate_b_id},
               "request_denied")
    pending_b = call_ok(
        agent_uid, agent_env, agent_token_file, "semantic_candidate_inspect",
        {"id": candidate_b_id})
    _require(pending_b.get("status") == "pending",
             f"revoked reviewer mutated proposal: {pending_b}")
    empty = call_ok(
        agent_uid, agent_env, reader_token_file, "memory_search",
        {"query": phrase_b, "limit": 5, "prefetch": False})
    _require(empty.get("results") == [],
             f"revoked proposal became searchable: {empty}")
    counts = _database_counts(database)
    _require(counts == {"memories": 1, "promotions": 1, "review_events": 1},
             f"revoked decisions created durable state: {counts}")
    result["checks"]["revoked_reviewer_decisions_denied"] = {
        "error": "request_denied",
        "decisions_denied": ["candidate_review_approve",
                             "semantic_candidate_reject",
                             "candidate_review_preview"],
    }

    _stop_process(keeper)
    _stop_process(authority)
    processes.clear()
    result["authority_log_clean"] = "Traceback" not in _log_tail(log_path, 100000)


def cleanup_command(state_path):
    if not state_path.exists():
        print(json.dumps({"cleanup": "no_state"}))
        return 0
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"could not read cleanup state: {exc}", file=sys.stderr)
        return 1
    errors, report = _perform_cleanup(state)
    if errors:
        print(json.dumps({"teardown": report, "errors": errors},
                         sort_keys=True), file=sys.stderr)
        return 1
    _cleanup_state_path(state_path)
    print(json.dumps({"teardown": report}, sort_keys=True))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path,
                        help="path used for state handoff to --cleanup")
    parser.add_argument("--cleanup", type=Path,
                        help="clean up the identities and files recorded in STATE")
    args = parser.parse_args(argv)
    if args.cleanup is not None:
        return cleanup_command(args.cleanup)
    if os.geteuid() != 0:
        print("protected-deployment-isolation must run as root inside the "
              "disposable CI runner; it refuses to run on a developer host",
              file=sys.stderr)
        return 2
    state_file = args.state
    if state_file is None:
        state_file = Path(f"/tmp/palimpsest-isolation-state-{os.getpid()}.json")
    state = {"root_dir": None, "users": [], "groups": [], "paths": [], "uids": []}
    _write_state(state_file, state)
    result = {"job": "protected-deployment-isolation",
              "layout": "supported two-identity deployment layout",
              "proves": "the supported layout works; not that a host is configured this way",
              "namespace": NAMESPACE, "workspace": WORKSPACE, "checks": {}}
    processes = []
    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        previous[signum] = signal.getsignal(signum)
        signal.signal(signum, _signal_interrupt)
    failure = None
    try:
        try:
            execute(state, state_file, result, processes)
        except BaseException as exc:
            failure = exc
            raise
        finally:
            errors, report = _perform_cleanup(state, processes)
            result["teardown"] = report
            if errors:
                detail = "teardown verification failed: " + " | ".join(errors)
                print(detail, file=sys.stderr)
                if failure is None:
                    raise AssertionError(detail)
            else:
                _cleanup_state_path(state_file)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    raise SystemExit(main())
