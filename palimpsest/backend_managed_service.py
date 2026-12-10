"""Connect verified release probes to an owned SQLite maintenance lifecycle.

This internal path never serves the live database with a candidate. It stages
explicit releases, holds an already quiesced supervisor's fence, and uses only
verified, separately restored, read-only mounts. It is not a public launcher.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import socket
import stat
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from palimpsest import operator_mode, recovery_drill
from palimpsest.backend_release_runtime import verified_backend_runtimes
from palimpsest.backend_supervisor import (
    ManagedAuthority,
    SupervisorError,
    _deadline,
    _receive_pidfd,
    _remaining,
    _sandbox_base,
    _wait_pidfd,
)
from palimpsest.backend_update_rehearsal import ProbeRejected, rehearse_cold_start

# Driver runs as PID 1 and sends its own pidfd before it ever imports or starts
# the released server. Exit 20 is an explicit verification refusal after drain.
_DRIVER = r'''
import hashlib, http.client, json, os, socket, sys
from threading import Thread
if os.getpid() != 1 or os.path.exists('/authority') or os.path.exists('/home'):
    raise SystemExit(21)
control = socket.socket(fileno=0)
pidfd = os.pidfd_open(os.getpid())
try:
    socket.send_fds(control, [b'I'], [pidfd])
finally:
    os.close(pidfd)
message = control.recv(4096)
control.close()
if not message.startswith(b'S'):
    raise SystemExit(21)
credential, record_id, content_digest = json.loads(message[1:])
sys.path.insert(0, '/release')
from adapters.global_http import _ShutdownFlag, serve


def request(port, path, *, token=None, args=None):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        headers = {} if token is None else {'Authorization': 'Bearer ' + token}
        if args is not None:
            headers['Content-Type'] = 'application/json'
        connection.request('GET' if args is None else 'POST', path,
                           None if args is None else json.dumps(args), headers)
        response = connection.getresponse()
        result = response.read(1_048_577)
        if len(result) > 1_048_576:
            raise ValueError('probe response too large')
        return response.status, json.loads(result)
    finally:
        connection.close()


shutdown = _ShutdownFlag()
with serve('/restore/authority.sqlite3', '127.0.0.1', 0, None, shutdown_flag=shutdown) as server:
    if not server.RequestHandlerClass.service.store.read_only:
        raise SystemExit(21)
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
    thread.start()
    verified = False
    try:
        port = server.server_address[1]
        denied, _ = request(port, '/v1/health')
        health, state = request(port, '/v1/health', token=credential)
        inspected, reply = request(port, '/v1/dispatch', token=credential,
                                   args={'operation': 'inspect', 'args': {'id': record_id}})
        record = reply.get('result') or {}
        text = record.get('content')
        verified = (denied == 401 and health == 200 and state.get('engine') == 'Palimpsest'
                    and inspected == 200 and record.get('id') == record_id and isinstance(text, str)
                    and hashlib.sha256(text.encode()).hexdigest() == content_digest)
    finally:
        shutdown.set()
        server.shutdown()
        thread.join()
    if not server.wait_for_active_requests(2):
        raise SystemExit(21)
raise SystemExit(0 if verified else 20)
'''

_TOKEN = re.compile(r"[A-Za-z0-9._~-]{1,512}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_ACTOR = SimpleNamespace(agent="managed-release-check", deployment="local", workspace="global")


def _verified_payload(credential, record_id, content_sha256):
    if not isinstance(credential, str) or not _TOKEN.fullmatch(credential):
        raise SupervisorError("release verification requires an existing supported bearer credential")
    if not isinstance(record_id, str) or not 0 < len(record_id) <= 128:
        raise SupervisorError("release verification requires the retained record ID")
    if not isinstance(content_sha256, str) or not _SHA.fullmatch(content_sha256):
        raise SupervisorError("release verification requires the expected record content digest")
    packet = b"S" + json.dumps([credential, record_id, content_sha256]).encode()
    if len(packet) >= 4096:
        raise SupervisorError("release verification evidence is too large")
    return packet


def _stop_broken_child(child, pidfd):
    try:
        if pidfd is not None:
            if not _wait_pidfd(pidfd, 0):
                try:
                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if not _wait_pidfd(pidfd, 2):
                raise SupervisorError("release probe namespace exit is unresolved")
        elif child.poll() is None:
            # Before receiving a pidfd the driver gets no release-start packet.
            child.kill()
        child.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SupervisorError("release probe cleanup is unresolved") from exc


def _launch_read_only(tree, snapshot, packet, *, timeout=15):
    deadline = _deadline(timeout)
    command = [
        *_sandbox_base(), "--ro-bind", str(tree), "/release", "--ro-bind", str(snapshot), "/restore",
        "/usr/bin/python3", "-I", "-S", "-B", "-c", _DRIVER,
    ]
    child = pidfd = None
    control, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with control:
        try:
            with peer:
                child = subprocess.Popen(command, stdin=peer.fileno(), stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, env={}, cwd="/")
            pidfd = _receive_pidfd(control, deadline)
            control.settimeout(_remaining(deadline))
            control.sendall(packet)
            status = child.wait(timeout=_remaining(deadline))
            if not _wait_pidfd(pidfd, _remaining(deadline)):
                raise SupervisorError("release probe namespace did not exit")
        except BaseException as exc:
            if child is not None:
                _stop_broken_child(child, pidfd)
            if isinstance(exc, (OSError, subprocess.TimeoutExpired)):
                raise SupervisorError("read-only release probe could not complete") from exc
            raise
        finally:
            if pidfd is not None:
                os.close(pidfd)
    return status


def _inventory(directory):
    files = {}
    for path in directory.iterdir():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise SupervisorError("restore contains an unowned or non-regular file")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1 << 20):
                digest.update(chunk)
        files[path.name] = (stat.S_IMODE(info.st_mode), digest.hexdigest())
    return files


def rehearse_managed_cold_start(owner, control_root, *, now, versions, database_id, credential, record_id, content_sha256):
    """Run the scheduled state machine through the real managed backup/probe path.

    The supervisor must already have established quiescence and remains fenced.
    The callback is fixed; no caller-supplied commands, wheel paths, cache, or
    source database paths are accepted. The durable journal is for rehearsal
    selection only; its active digest is never installed or served on live data.
    """
    if not isinstance(owner, ManagedAuthority):
        raise SupervisorError("managed rehearsal requires an owned, quiesced SQLite supervisor")
    if Path(control_root).resolve().is_relative_to(owner.database.parent):
        raise SupervisorError("managed rehearsal control state must be outside authority data")
    packet = _verified_payload(credential, record_id, content_sha256)
    with verified_backend_runtimes(versions) as runtimes, tempfile.TemporaryDirectory(prefix="palimpsest-managed-restore-") as work:
        work = Path(work)
        backup = work / "backup.sqlite3"
        evidence = work / "evidence.json"

        def verify(digest, _checkpoint, fenced_source):
            tree = runtimes.get(digest)
            if tree is None:
                raise SupervisorError("selected release is not canonically verified in this rehearsal")
            if not backup.exists():
                recovery_drill.backup(fenced_source, backup, evidence, expected_database_id=database_id)
            with tempfile.TemporaryDirectory(prefix="copy-", dir=work) as temp:
                snapshot = Path(temp)
                database = snapshot / "authority.sqlite3"
                recovery_drill.restore_drill(backup, database, evidence, expected_database_id=database_id)
                operator_mode.configure(operator_mode.default_path(database), expected_revision=0,
                                        desired_mode=operator_mode.DEGRADED_READ_ONLY,
                                        reason="Read-only verified release rehearsal", principal=_ACTOR)
                before = _inventory(snapshot)
                status = _launch_read_only(tree, snapshot, packet)
                if _inventory(snapshot) != before:
                    raise SupervisorError("read-only release probe changed its verified restore")
                if status == 20:
                    raise ProbeRejected("read-only release protocol did not verify")
                if status != 0:
                    raise SupervisorError("verified release refused read-only service startup or clean shutdown")
                return True

        return rehearse_cold_start(control_root, now=now, quiesced_source=owner.backup_source(), probe=verify,
                                   verified_digests=runtimes.keys())
