"""Internal, one-shot lifecycle for a newly created SQLite authority.

Not an updater, daemon, or public command. No adoption or restart of an existing
path, arbitrary program, released candidate, or external service. The caller
must reserve this OS account's authority access to the supervisor and its child;
filesystem permissions do not exclude root or other programs of the same UID.
"""
from __future__ import annotations

import http.client
import json
import math
import os
import platform
import secrets
import selectors
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Lock, Thread
from types import SimpleNamespace

from contracts.operations import ContractError
from palimpsest import operator_mode

_DB_NAME = "authority.sqlite3"
_READY = b"authenticated-health-ok\n"
_STOPPED = b"listener-drained\n"
_IDENTITY = b"I"
_START = b"S"
_BOOTSTRAP = b"E"
_PROBE_RECORD = "Palimpsest managed SQLite startup verification record"
_SERVICE_ENTRY = (
    "import sys; sys.path.insert(0, '/runtime'); "
    "from palimpsest.backend_supervisor import _serve_owned; _serve_owned()"
)


class SupervisorError(RuntimeError):
    """Authority ownership, readiness, or quiescence could not be established."""


def _deadline(timeout: float) -> float:
    if not math.isfinite(timeout) or timeout <= 0:
        raise SupervisorError("timeout must be positive and finite")
    return time.monotonic() + timeout


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _validate_parent(parent: Path) -> None:
    private_ancestor = False
    for path in (*reversed(parent.parents), parent):
        info = path.lstat()
        # A trusted sticky ancestor (e.g. /tmp) cannot be used by a different
        # unprivileged UID to replace our owned private directory entry.
        if (
            not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
            or (not private_ancestor and info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
        ):
            raise SupervisorError("authority path contains an untrusted directory")
        private_ancestor |= info.st_uid == os.getuid() and not info.st_mode & 0o077
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise SupervisorError("authority parent must be owner-private (0700)")


def _sandbox_base() -> list[str]:
    return [
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--as-pid-1", "--disable-userns",
        "--new-session", "--die-with-parent", "--clearenv",
        "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/lib", "/lib",
        "--ro-bind-try", "/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
        "--tmpfs", "/tmp", "--setenv", "HOME", "/tmp", "--chdir", "/tmp",
    ]


def _command(directory_fd: int) -> list[str]:
    runtime = Path(__file__).resolve().parent.parent
    return [
        *_sandbox_base(),
        "--ro-bind", str(runtime / "adapters"), "/runtime/adapters",
        "--ro-bind", str(runtime / "contracts"), "/runtime/contracts",
        "--ro-bind", str(runtime / "palimpsest"), "/runtime/palimpsest",
        "--bind-fd", str(directory_fd), "/authority",
        "/usr/bin/python3", "-I", "-S", "-B", "-c", _SERVICE_ENTRY,
    ]


def _expect(process: subprocess.Popen[bytes], expected: bytes, deadline: float) -> None:
    output = process.stdout
    assert output is not None
    with selectors.DefaultSelector() as selector:
        selector.register(output, selectors.EVENT_READ)
        for byte in expected:
            if not selector.select(_remaining(deadline)) or output.read(1) != bytes([byte]):
                raise SupervisorError("private service did not confirm its lifecycle transition")


def _receive_pidfd(control: socket.socket, deadline: float) -> int:
    control.settimeout(_remaining(deadline))
    msg, descriptors, flags, _ = socket.recv_fds(control, 1, 1, socket.MSG_CMSG_CLOEXEC)
    if msg != _IDENTITY or len(descriptors) != 1 or flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
        for descriptor in descriptors:
            os.close(descriptor)
        raise SupervisorError("private service did not transfer namespace identity")
    return descriptors[0]


def _wait_pidfd(pidfd: int, timeout: float) -> bool:
    with selectors.DefaultSelector() as selector:
        selector.register(pidfd, selectors.EVENT_READ)
        return bool(selector.select(timeout))


def _publish(message: bytes) -> None:
    sys.stdout.buffer.write(message)
    sys.stdout.buffer.flush()


def _health(port: int, auth: dict) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/v1/health", headers=auth)
        response = connection.getresponse()
        return response.status, response.read(65_537)
    finally:
        connection.close()


def _serve_owned() -> None:
    if os.getpid() != 1:
        raise SupervisorError("service must be the private PID namespace init")
    with socket.socket(fileno=0) as control:
        pidfd = os.pidfd_open(os.getpid())
        try:
            socket.send_fds(control, [_IDENTITY], [pidfd])
        finally:
            os.close(pidfd)
        start = control.recv(1)
        if start not in (_START, _BOOTSTRAP):
            raise SupervisorError("supervisor did not authorize private service startup")
        if start == _BOOTSTRAP:
            _run_listener(control, bootstrap=True)
        else:
            _run_listener(control)


def _run_listener(control: socket.socket, *, bootstrap=False) -> None:
    from adapters.global_http import _ShutdownFlag, serve

    os.umask(0o077)
    credential = secrets.token_urlsafe(32)
    shutdown = _ShutdownFlag()
    with serve(
        "/authority/" + _DB_NAME, "127.0.0.1", 0, credential,
        shutdown_flag=shutdown,
    ) as server:
        listener = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        listener.start()
        try:
            port = server.server_address[1]
            denied, _ = _health(port, {})
            status, body = _health(port, {"Authorization": "Bearer " + credential})
            if denied != 401 or status != 200 or len(body) > 65_536 or json.loads(body).get("engine") != "Palimpsest":
                raise SupervisorError("owned service failed authenticated health")
            if bootstrap:
                service = server.RequestHandlerClass.service
                principal = service.security.authenticate(credential)
                row = service.dispatch("remember", {"content": _PROBE_RECORD, "source": "managed-backend"},
                                       principal=principal)
                control.sendall(json.dumps([credential, row["id"]]).encode())
            _publish(_READY)
            if control.recv(1) != b"":
                raise SupervisorError("unexpected supervisor control message")
        finally:
            shutdown.set()
            server.shutdown()
            listener.join()
        if not server.wait_for_active_requests(2):
            raise SupervisorError("owned service did not drain HTTP handlers")
    _publish(_STOPPED)


class ManagedAuthority:
    """Lifecycle owner; use enroll() as a context manager, never reattach."""

    def __init__(self, path: Path, directory_fd: int, parent_fd: int):
        self._path = path
        self._directory_fd = directory_fd
        self._parent_fd = parent_fd
        self._child: subprocess.Popen[bytes] | None = None
        self._pidfd: int | None = None
        self._control: socket.socket | None = None
        self._phase = "enrolled"
        self._revision: int | None = None
        self._db_identity = None
        self._guard = Lock()

    @classmethod
    @contextmanager
    def enroll(cls, path: Path):
        """Atomically claim an absent path, leaving it claimed even on failure."""
        if platform.system() != "Linux" or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            raise SupervisorError("managed SQLite requires Linux with pidfd support")
        target = Path(path).absolute()
        if ".." in target.parts or target == target.parent:
            raise SupervisorError("authority path must be canonical")
        directory_fd = parent_fd = None
        try:
            _validate_parent(target.parent)
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            parent_fd = os.open(target.parent, flags)
            os.mkdir(target.name, mode=0o700, dir_fd=parent_fd)
            directory_fd = os.open(target.name, flags, dir_fd=parent_fd)
            os.fchmod(directory_fd, 0o700)
            os.fsync(directory_fd)
            os.fsync(parent_fd)
        except BaseException as exc:
            if directory_fd is not None:
                os.close(directory_fd)
            if parent_fd is not None:
                os.close(parent_fd)
            if isinstance(exc, OSError):
                raise SupervisorError("cannot exclusively enroll a new authority directory") from exc
            raise
        owner = cls(target, directory_fd, parent_fd)
        try:
            yield owner
        finally:
            with owner._guard:
                owner._phase = "closed"
                try:
                    owner._cleanup()
                finally:
                    if owner._pidfd is not None:
                        os.close(owner._pidfd)
                        owner._pidfd = None
                    os.close(directory_fd)
                    os.close(parent_fd)

    @property
    def database(self) -> Path:
        return self._path / _DB_NAME

    @property
    def child_alive(self) -> bool:
        return self._child is not None and self._child.poll() is None

    def _check_directory(self) -> None:
        _validate_parent(self._path.parent)
        if _identity(self._path.parent.lstat()) != _identity(os.fstat(self._parent_fd)):
            raise SupervisorError("enrolled authority parent identity changed")
        info = self._path.lstat()
        if (
            not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or _identity(info) != _identity(os.fstat(self._directory_fd))
        ):
            raise SupervisorError("enrolled authority directory identity changed")

    def _database_identity(self) -> tuple[int, int]:
        info = self.database.lstat()
        if (
            not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise SupervisorError("enrolled database is not an owned regular file")
        return _identity(info)

    def _cleanup(self) -> None:
        child = self._child
        control, self._control = self._control, None
        if control is not None:
            control.close()
        if child is None:
            return
        assert child.stdout is not None
        try:
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                if self._pidfd is None:
                    # No service could open the DB before receiving START.
                    child.kill()
            if self._pidfd is not None:
                if not self._namespace_exited(0):
                    try:
                        signal.pidfd_send_signal(self._pidfd, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if not self._namespace_exited(1):
                    raise SupervisorError("private namespace init exit is unresolved")
            child.wait(timeout=1)
            if self._pidfd is not None:
                os.close(self._pidfd)
                self._pidfd = None
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SupervisorError("private service cleanup is unresolved; authority remains unusable") from exc
        finally:
            child.stdout.close()

    def _namespace_exited(self, timeout: float) -> bool:
        assert self._pidfd is not None
        return _wait_pidfd(self._pidfd, timeout)

    def _authorize_child(self, deadline: float, *, bootstrap=False) -> None:
        assert self._control is not None
        self._pidfd = _receive_pidfd(self._control, deadline)
        self._control.sendall(_BOOTSTRAP if bootstrap else _START)

    def _cleanup_failed_transition(self, failure: BaseException) -> None:
        try:
            self._cleanup()
        except SupervisorError as cleanup:
            raise cleanup from failure

    def start(self, *, timeout: float = 10, bootstrap=False) -> dict:
        with self._guard:
            deadline = _deadline(timeout)
            if self._phase != "enrolled":
                raise SupervisorError("authority may only start once after fresh enrollment")
            self._phase = "failed"
            try:
                self._check_directory()
                if os.listdir(self._directory_fd):
                    raise SupervisorError("enrolled authority directory is no longer empty")
                self._control, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
                with peer:
                    self._child = child = subprocess.Popen(
                        _command(self._directory_fd), pass_fds=(self._directory_fd,),
                        stdin=peer.fileno(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        cwd="/", env={}, bufsize=0,
                    )
                if bootstrap:
                    self._authorize_child(deadline, bootstrap=True)
                else:
                    self._authorize_child(deadline)
                _expect(child, _READY, deadline)
                result = {"health_status": 200, "engine": "Palimpsest"}
                if bootstrap:
                    self._control.settimeout(_remaining(deadline))
                    credential, record_id = json.loads(self._control.recv(1024))
                    result.update(credential=credential, record_id=record_id)
                if not self.child_alive:
                    raise SupervisorError("owned service exited before startup finished")
                self._check_directory()
                self._db_identity = self._database_identity()
            except BaseException as exc:
                self._cleanup_failed_transition(exc)
                if isinstance(exc, OSError):
                    raise SupervisorError("cannot start the private SQLite service") from exc
                raise
            self._phase = "running"
            return result

    def quiesce(self, *, timeout: float = 10) -> None:
        with self._guard:
            deadline = _deadline(timeout)
            if self._phase != "running":
                raise SupervisorError("no owned running service to quiesce")
            self._phase = "failed"
            mode = operator_mode.default_path(self.database)
            try:
                child = self._child
                if child is None or child.poll() is not None:
                    raise SupervisorError("no owned running service to quiesce")
                assert self._control is not None
                self._check_directory()
                if self._database_identity() != self._db_identity:
                    raise SupervisorError("enrolled database identity changed")
                state = operator_mode.configure(
                    mode, desired_mode=operator_mode.DEGRADED_READ_ONLY,
                    expected_revision=0, reason="Managed SQLite service quiescence",
                    principal=SimpleNamespace(agent="backend-supervisor", deployment="local", workspace="global"),
                    deadline=deadline,
                )
                self._control.shutdown(socket.SHUT_WR)
                _expect(child, _STOPPED, deadline)
                # Bubblewrap waits for the namespace init. The kernel shuts down
                # its entire PID namespace on init exit, not just a process group.
                if child.wait(timeout=_remaining(deadline)) != 0 or not self._namespace_exited(_remaining(deadline)):
                    raise SupervisorError("private service namespace did not exit cleanly")
                self._check_directory()
            except BaseException as exc:
                self._cleanup_failed_transition(exc)
                if isinstance(exc, (ContractError, OSError, sqlite3.OperationalError, subprocess.TimeoutExpired)):
                    raise SupervisorError("could not establish fenced service quiescence") from exc
                raise
            self._revision = state["revision"]
            self._phase = "quiesced"

    @contextmanager
    def backup_source(self, *, timeout: float = 10):
        """Hold the canonical fence while a caller performs read-only backup I/O."""
        with self._guard:
            deadline = _deadline(timeout)
            if self._phase != "quiesced" or self._child is None or self._child.returncode != 0:
                raise SupervisorError("backup requires proven owned-service quiescence")
            assert self._revision is not None
            with ExitStack() as fence:
                try:
                    fence.enter_context(operator_mode.hold_read_only(
                        operator_mode.default_path(self.database), expected_revision=self._revision,
                        deadline=deadline,
                    ))
                    self._check_directory()
                    if self._database_identity() != self._db_identity:
                        raise SupervisorError("enrolled database identity changed")
                except (ContractError, OSError, sqlite3.OperationalError) as exc:
                    raise SupervisorError("cannot retain the read-only backup fence") from exc
                yield self.database
