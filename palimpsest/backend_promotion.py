"""Internal managed SQLite promotion with a persistent client-admission fence.

This restricted in-process transport is not a public listener or scheduler.
Only a freshly enrolled, drained authority can prepare generations. No backup
or source directory is ever mounted into a released process.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock

from palimpsest import recovery_drill
from palimpsest.backend_generation_journal import GenerationJournal
from palimpsest.backend_managed_service import (
    _DRIVER,
    _inventory,
    _stop_broken_child,
    _verified_payload,
)
from palimpsest.backend_owner_ledger import reserve_writable_trial
from palimpsest.backend_release_runtime import verified_backend_runtimes
from palimpsest.backend_supervisor import (
    ManagedAuthority,
    SupervisorError,
    _deadline,
    _receive_pidfd,
    _remaining,
    _sandbox_base,
    _validate_parent,
    _wait_pidfd,
)
from palimpsest.backend_update_journal import _epoch, _private_file, _sync_dir, _token

_DB = "authority.sqlite3"
_SEAL = "generation.json"


class _ReapedProbeRefusal(SupervisorError):
    """The selected service failed verification and exact exit was observed."""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _inode(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _private_directory(path):
    path = Path(path).absolute()
    if path != path.resolve(strict=True):
        raise SupervisorError("generation directory is not stable and canonical")
    _validate_parent(path)
    return path


def _read_seal(path, expected_sha):
    _private_file(path.lstat())
    with path.open("rb") as handle:
        raw = handle.read(16_385)
    if len(raw) > 16_384 or _sha(raw) != expected_sha:
        raise SupervisorError("persistent generation seal changed")
    return json.loads(raw)


def _write_seal(path, raw):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _seal_generation(generations, backup, evidence, *, database_id, binding, digest, version):
    folder = Path(tempfile.mkdtemp(prefix=".pending-", dir=generations))
    data = folder / "data"
    data.mkdir(mode=0o700)
    database = data / _DB
    recovery_drill.restore_drill(backup, database, evidence, expected_database_id=database_id)
    # Match ordinary legacy startup without allowing any change to the data.
    sidecar = data / (_DB + ".service-mode.json.lock")
    fd = os.open(sidecar, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    before = _inventory(data)
    seal = _json(dict(binding=binding, database_id=database_id, data_inode=_inode(data),
                      database_inode=_inode(database), initial=before, version=version,
                      wheel=digest, nonce=secrets.token_hex(16)))
    generation = _sha(seal)
    _write_seal(folder / _SEAL, seal)
    _sync_dir(data)
    _sync_dir(folder)
    final = generations / generation
    if os.path.lexists(final):
        raise SupervisorError("persistent generation already exists")
    folder.rename(final)
    _sync_dir(generations)
    return generation


def _read_generation(root, generation, binding, *, pristine):
    if not _token(generation):
        raise SupervisorError("invalid persistent generation identity")
    parent = _private_directory(root / "generations" / generation)
    state = _read_seal(parent / _SEAL, generation)
    if (state["binding"] != binding or not _token(state["wheel"])
            or not isinstance(state["database_id"], str) or not state["database_id"]):
        raise SupervisorError("persistent generation ownership binding changed")
    data = _private_directory(parent / "data")
    database = data / _DB
    if _inode(data) != state["data_inode"] or _inode(database) != state["database_inode"]:
        raise SupervisorError("persistent generation database or directory was replaced")
    with database.open("rb") as stream:
        header = stream.read(20)
    before = _inventory(data)
    initial = {name: tuple(record) for name, record in state["initial"].items()}
    if (header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01"
            or set(before) != set(initial) or any(before[k] != initial[k] for k in before if k != _DB)
            or (pristine and before != initial)):
        raise SupervisorError("persistent generation startup inventory does not match its seal")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT value FROM schema_meta WHERE key='database_id' LIMIT 2").fetchall()
    if rows != [(state["database_id"],)]:
        raise SupervisorError("persistent generation database identity changed")
    return data, state, before


def prepare_generation_pair(owner, root, *, versions, database_id, deployment_digest, not_before):
    """Prepare two distinct untouched generations from one verified backup."""
    if (not isinstance(owner, ManagedAuthority) or not _token(deployment_digest)
            or not isinstance(versions, tuple) or len(versions) != 2 or not _epoch(not_before)):
        raise SupervisorError("promotion requires owned SQLite, two explicit versions and a configuration digest")
    root = Path(root).absolute()
    if root != root.resolve():
        raise SupervisorError("generation storage path must be canonical")
    if root.resolve().is_relative_to(owner.database.parent):
        raise SupervisorError("generation storage may not be inside the source authority")
    _validate_parent(root.parent)
    with verified_backend_runtimes(versions) as runtimes, owner.backup_source() as source:
        # The staged mapping preserves the explicit requested version order.
        old, new = runtimes
        root.mkdir(mode=0o700)
        generations = root / "generations"
        generations.mkdir(mode=0o700)
        enrolled = _json(dict(database_id=database_id, source_inode=_inode(source),
                              source_directory_inode=_inode(source.parent), root_inode=_inode(root),
                              deployment_sha256=deployment_digest, not_before=not_before))
        binding = _sha(enrolled)
        _write_seal(root / "enrollment.json", enrolled)
        backup_dir = root / "backup"
        backup_dir.mkdir(mode=0o700)
        backup, evidence = backup_dir / "source.sqlite3", backup_dir / "evidence.json"
        recovery_drill.backup(source, backup, evidence, expected_database_id=database_id)
        initial, candidate = (_seal_generation(generations, backup, evidence, database_id=database_id,
                                               binding=binding, digest=digest, version=version)
                               for digest, version in zip((old, new), versions, strict=True))
        with GenerationJournal.create(root / "control", binding=binding, active=initial) as journal:
            journal.prepare(candidate)
        _sync_dir(root)
        _sync_dir(root.parent)
    return {"binding": binding, "previous": initial, "candidate": candidate}


@contextmanager
def _listener(tree, data, before, packet, *, on_verified, timeout):
    deadline = _deadline(timeout)
    argv = [*_sandbox_base(), "--ro-bind", str(tree), "/release", "--bind", str(data), "/restore",
            "/usr/bin/python3", "-I", "-S", "-B", "-c", _DRIVER]
    control, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    child = pidfd = None
    with control:
        try:
            with peer:
                child = subprocess.Popen(argv, stdin=peer.fileno(), stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, env={}, cwd="/")
            pidfd = _receive_pidfd(control, deadline)
            control.settimeout(_remaining(deadline))
            control.sendall(packet)
            if control.recv(1) != b"R":
                raise SupervisorError("persistent listener did not report pre-request readiness")
            if _inventory(data) != before:
                control.shutdown(socket.SHUT_WR)  # Do not authorize any HTTP.
                if child.wait(timeout=_remaining(deadline)) == 21 and _wait_pidfd(pidfd, _remaining(deadline)):
                    raise _ReapedProbeRefusal("persistent listener changed the generation before HTTP")
                raise SupervisorError("persistent listener refused pre-request startup verification")
            control.settimeout(_remaining(deadline))
            control.sendall(b"V")
            if control.recv(1) != b"H":
                if child.wait(timeout=_remaining(deadline)) == 20 and _wait_pidfd(pidfd, _remaining(deadline)):
                    raise _ReapedProbeRefusal("persistent listener failed authenticated protocol verification")
                raise SupervisorError("persistent listener did not provide safe verification evidence")
            on_verified()  # Durable admission must precede the transport handoff.
            control.sendall(b"A")

            channel = Lock()
            failed = False

            def dispatch(operation, args):
                nonlocal failed
                if operation not in ("health", "inspect", "remember") or not isinstance(args, dict):
                    raise SupervisorError("operation is outside the private service profile")
                frame = _json([operation, args])
                if len(frame) > 65_536:
                    raise SupervisorError("private service request exceeds transport limit")
                with channel:
                    if failed:
                        raise SupervisorError("private service channel requires a clean restart")
                    try:
                        control.settimeout(timeout)
                        control.sendall(frame)
                        response = control.recv(65_537)
                        if not response or len(response) > 65_536:
                            raise ValueError("invalid private service frame")
                        status, payload = json.loads(response)
                        if type(status) is not int or not 100 <= status <= 599 or not isinstance(payload, dict):
                            raise ValueError("invalid private service response")
                        return status, payload
                    except (OSError, ValueError) as exc:
                        failed = True
                        raise SupervisorError("private service outcome uncertain; do not blindly retry a write") from exc

            yield dispatch
            with channel:
                failed = True
                control.shutdown(socket.SHUT_WR)
            deadline = _deadline(timeout)
            if child.wait(timeout=_remaining(deadline)) != 0 or not _wait_pidfd(pidfd, _remaining(deadline)):
                raise SupervisorError("persistent listener did not prove a clean stop")
        except BaseException:
            if child is not None:
                _stop_broken_child(child, pidfd)
            raise
        finally:
            if pidfd is not None:
                os.close(pidfd)


@contextmanager
def open_generation_service(root, *, binding, credential, record_id, content_sha256, timeout=15, now=None):
    """Verify the selected generation, then expose its restricted local service.

    A clean restart uses only the durable active generation. Any unconfirmed
    exit leaves a pending reservation; do not retry or fall back around it.
    """
    root = _private_directory(root)
    if not _token(binding):
        raise SupervisorError("invalid persistent service enrollment binding")
    enrollment = _read_seal(root / "enrollment.json", binding)
    if enrollment["root_inode"] != _inode(root) or not _epoch(enrollment["not_before"]):
        raise SupervisorError("persistent service enrollment changed")
    now = int(time.time()) if now is None else now
    if not _epoch(now):
        raise SupervisorError("invalid persistent service startup clock")
    packet = _verified_payload(credential, record_id, content_sha256, writable_trial=True, persistent=True)
    with GenerationJournal.open(root / "control", binding=binding) as journal, \
            reserve_writable_trial(root / "service-owner", binding=binding) as reaped:
        may_have_child = False
        try:
            plan = journal.state()
            pending = plan["phase"] in ("prepared", "selected")
            if pending and now < enrollment["not_before"]:
                raise SupervisorError("persistent service promotion is not due; both generations remain offline")
            active = plan["candidate"] if pending else plan["active"]
            ids = (active, plan["previous"]) if pending else (active,)
            entries = {key: _read_generation(root, key, binding, pristine=pending) for key in ids}
            versions = tuple(dict.fromkeys(entry[1]["version"] for entry in entries.values()))
            with verified_backend_runtimes(versions) as runtimes:
                if any(entry[1]["wheel"] not in runtimes for entry in entries.values()):
                    raise SupervisorError("both selected and rollback generation release digests must verify")
                for key in ids:
                    data, seal, before = entries[key]
                    if journal.state()["phase"] == "prepared":
                        journal.select()

                    def admit():
                        if journal.state()["phase"] == "selected":
                            journal.admit()

                    try:
                        may_have_child = True
                        with _listener(runtimes[seal["wheel"]], data, before, packet,
                                       on_verified=admit, timeout=timeout) as dispatch:
                            yield dispatch
                        may_have_child = False
                        break
                    except _ReapedProbeRefusal:
                        may_have_child = False
                        if journal.state()["phase"] != "selected":
                            raise
                        journal.rollback()
            if journal.state()["phase"] == "admitted":
                journal.finish()
        finally:
            if not may_have_child:
                reaped()
