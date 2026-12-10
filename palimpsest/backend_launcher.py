"""Explicit foreground owner for a newly enrolled Linux SQLite deployment."""
from __future__ import annotations

import argparse
import hmac
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Timer
from typing import cast

from palimpsest.backend_generation_journal import GenerationJournal
from palimpsest.backend_managed_service import _verified_payload
from palimpsest.backend_owner_ledger import OwnershipError
from palimpsest.backend_promotion import (
    PromotionNotDue,
    _bound_enrollment,
    _host_boot,
    _inode,
    _json,
    _private_directory,
    _read_generation,
    _read_seal,
    _sha,
    _write_seal,
    open_generation_service,
    prepare_generation_pair,
    prepare_serving_update,
)
from palimpsest.backend_release_runtime import verified_backend_runtimes
from palimpsest.backend_supervisor import (
    _PROBE_RECORD,
    ManagedAuthority,
    SupervisorError,
    _validate_parent,
)
from palimpsest.backend_update_journal import (
    JournalError,
    _epoch,
    _private_file,
    _sync_dir,
)
from palimpsest.updater import UpdateError, _parse_version

_MAX_BODY = 16_384
_CLIENT_SECONDS = 5
_PROFILE = {"format": 1, "backend": "sqlite", "manager": "dedicated-linux-uid"}


def _require_profile():
    if os.geteuid() == 0 or os.getuid() != os.geteuid():
        raise SupervisorError("managed SQLite requires a dedicated unprivileged Linux UID")
    _host_boot()


def _enroll(path, port, current, target, not_before):
    current_version = _parse_version(current)
    if (not 1024 <= port <= 65535 or (target is None) != (not_before is None)
            or (target is not None and (not _epoch(not_before) or current_version >= _parse_version(target)))):
        raise SupervisorError("enrollment requires a nonprivileged port and either a single release or a newer scheduled target")
    versions = (current,) if target is None else (current, target)
    not_before = 1 if not_before is None else not_before
    _require_profile()
    path = Path(path).absolute()
    if path != path.resolve():
        raise SupervisorError("deployment path must be canonical")
    _validate_parent(path.parent)
    path.mkdir(mode=0o700)
    with ManagedAuthority.enroll(path / "bootstrap") as owner:
        ready = owner.start(bootstrap=True)
        owner.quiesce()
        with owner.backup_source() as source, closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
            database_id, = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()
        credential, record_id = ready["credential"], ready["record_id"]
        content_sha = _sha(_PROBE_RECORD.encode())
        _verified_payload(credential, record_id, content_sha)
        raw_credential = credential.encode() + b"\n"
        descriptor = _json(_PROFILE | {"port": port, "root_inode": _inode(path), "schedule": not_before,
                                      "record_id": record_id, "content_sha256": content_sha,
                                      "credential_sha256": _sha(raw_credential)})
        prepare_generation_pair(owner, path / "runtime", versions=versions, database_id=database_id,
                                deployment_digest=_sha(descriptor), record_id=record_id,
                                content_sha256=content_sha, not_before=not_before, trial_credential=credential)
    _write_seal(path / "credential", raw_credential)
    _sync_dir(path)
    _sync_dir(path.parent)
    # No restartable deployment exists before this descriptor is published.
    _write_seal(path / "deployment.json", descriptor)
    _sync_dir(path)


def _read_private(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        _private_file(os.fstat(stream.fileno()))
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise SupervisorError("invalid private deployment file size")
    return data


def _deployment(path):
    root = _private_directory(path)
    raw = _read_private(root / "deployment.json", 4096)
    config = json.loads(raw)
    if (type(config) is not dict or config.keys() != _PROFILE.keys() | {
        "root_inode", "port", "schedule", "record_id", "content_sha256", "credential_sha256",
    } or raw != _json(config) or any(type(config[k]) is not type(v) or config[k] != v for k, v in _PROFILE.items())
            or config["root_inode"] != _inode(root) or type(config["port"]) is not int
            or not 1024 <= config["port"] <= 65535 or not _epoch(config["schedule"])):
        raise SupervisorError("unsupported or changed managed deployment descriptor")
    key = _read_private(root / "credential", 513)
    if not key.endswith(b"\n") or not hmac.compare_digest(_sha(key), config["credential_sha256"]):
        raise SupervisorError("managed deployment credential changed")
    credential = key[:-1].decode("ascii")
    _verified_payload(credential, config["record_id"], config["content_sha256"])
    runtime = _private_directory(root / "runtime")
    receipt = _read_private(runtime / "enrollment.json", 16384)
    return runtime, config["port"], dict(binding=_sha(receipt), deployment_digest=_sha(raw), credential=credential,
                                         record_id=config["record_id"], content_sha256=config["content_sha256"], timeout=5)


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON member")
        out[key] = value
    return out


def _invalid_constant(_value):
    raise ValueError("invalid JSON constant")


def _expire(connection):
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _LoopbackHandler(BaseHTTPRequestHandler):
    @property
    def managed(self):
        return cast("_LoopbackServer", self.server)

    def handle(self):
        # socket timeouts alone allow slow clients to renew the budget with
        # each byte. This deadline also bounds reading and sending a reply.
        timer = Timer(_CLIENT_SECONDS, _expire, (self.connection,))
        timer.daemon = True
        timer.start()
        try:
            super().handle()
        finally:
            timer.cancel()

    def log_message(self, format, *args):
        pass  # Never log local Authorization headers, request targets or data.

    def send_error(self, code, *_args, **_kwargs):
        self._reply(code, {"error": "invalid request"})

    def _reply(self, status, payload):
        body = _json(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        values = self.headers.get_all("Authorization", [])
        if len(values) == 1 and hmac.compare_digest(values[0].encode("latin-1"), self.managed.authorization):
            return True
        self._reply(401, {"error": "unauthorized"})
        return False

    def _dispatch(self, operation, args):
        if self.managed.stop.requested:
            self._reply(503, {"error": "service is draining"})
            return
        try:
            status, payload = self.managed.dispatch(operation, args)
        except SupervisorError:
            self.managed.failed = True
            self.managed.stop.requested = True
            self._reply(503, {"error": "backend outcome uncertain; do not blindly retry a write"})
            return
        self._reply(status, payload)

    def do_GET(self):
        if not self._authorized():
            return
        if self.path != "/v1/health":
            self.send_error(404)
        elif "Transfer-Encoding" in self.headers or self.headers.get_all("Content-Length", []) not in ([], ["0"]):
            self.send_error(400)
        else:
            self._dispatch("health", {})

    def do_POST(self):
        if not self._authorized():
            return
        if self.path != "/v1/dispatch":
            self.send_error(404)
            return
        values = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or self.headers.get_all("Content-Type", []) != ["application/json"]
                or len(values) != 1 or not 0 < len(values[0]) <= 5 or not values[0].isascii() or not values[0].isdigit()):
            self.send_error(400)
            return
        size = int(values[0])
        if not 0 < size <= _MAX_BODY:
            self.send_error(413)
            return
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("incomplete request body")
            packet = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)
            if (type(packet) is not dict or packet.keys() != {"operation", "args"}
                    or packet["operation"] not in ("inspect", "remember") or type(packet["args"]) is not dict
                    or len(json.dumps([packet["operation"], packet["args"]], separators=(",", ":"),
                                      allow_nan=False)) > 65_536):
                raise ValueError("unsupported operation or arguments")
        except (ValueError, RecursionError):
            self.send_error(400)
            return
        self._dispatch(packet["operation"], packet["args"])


class _LoopbackServer(HTTPServer):
    dispatch: Callable[[str, dict], tuple[int, dict]]
    allow_reuse_address = True
    timeout = .2
    request_queue_size = 8
    failed = False

    def __init__(self, port, credential, stop):
        super().__init__(("127.0.0.1", port), _LoopbackHandler, bind_and_activate=False)
        self.authorization = ("Bearer " + credential).encode("ascii")
        self.stop = stop

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):
            self.failed = True
            self.stop.requested = True


class _Stop:
    requested = False

    def request(self, _signal, _frame):
        # No lock acquisition in a signal handler on the main thread.
        self.requested = True


def _schedule(path, target, deadline):
    _require_profile()
    target_version = _parse_version(target)
    if not _epoch(deadline) or len(target) > 64:
        raise SupervisorError("invalid managed update schedule")
    runtime, _, options = _deployment(path)
    binding = options["binding"]
    _bound_enrollment(runtime, binding, options["deployment_digest"], options["record_id"], options["content_sha256"])
    with GenerationJournal.open(runtime / "control", binding=binding) as owner:
        state = owner.state()
        if state["phase"] != "idle" or owner.launch() is not None or owner.update_started():
            raise JournalError("scheduling requires a cleanly stopped, committed generation")
        _, seal, _ = _read_generation(runtime, state["active"], binding, pristine=False)
        current = _parse_version(seal["version"])
        if target_version < current:
            raise SupervisorError("managed scheduling does not permit downgrades")
        if target_version != current:
            owner.schedule_update(target, deadline)


def _utc_now():
    return int(time.time())


def _serve(path):
    _require_profile()
    runtime, port, options = _deployment(path)
    stop = _Stop()
    previous = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, stop.request)
        with GenerationJournal.open(runtime / "control", binding=options["binding"]) as owner:
            _serve_owned(runtime, port, options, owner, stop)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _serve_owned(runtime, port, options, owner, stop):
    staged = None
    with ExitStack() as releases:
        while not stop.requested:
            schedule = owner.schedule()
            cutover = None
            with _LoopbackServer(port, options["credential"], stop) as server:
                # Reserve the port before selecting, but no listen until admission.
                server.server_bind()
                try:
                    with open_generation_service(runtime, _owner=owner, _runtimes=staged, **options) as server.dispatch:
                        if not stop.requested:
                            server.server_activate()
                            try:
                                while not stop.requested:
                                    if schedule is not None and _utc_now() >= schedule[2]:
                                        active, target, _ = schedule
                                        # Verify rollback and candidate while the old runtime is
                                        # still owned. A fetch refusal doesn't require a restart.
                                        seal = _read_seal(runtime / "generations" / active / "generation.json", active)
                                        try:
                                            staged = releases.enter_context(verified_backend_runtimes((seal["version"], target)))
                                            if next(iter(staged)) != seal["wheel"]:
                                                raise UpdateError("running release digest no longer verifies")
                                        except UpdateError:
                                            owner.discard_schedule(schedule)
                                            schedule = None
                                            print("scheduled update verification refused; keeping the current service", file=sys.stderr)
                                        else:
                                            cutover = schedule
                                            break
                                    server.handle_request()
                            finally:
                                server.server_close()
                    if server.failed:
                        raise SupervisorError("managed client service stopped after an uncertain request")
                except PromotionNotDue:
                    time.sleep(.5)
                    continue
            if cutover is None or stop.requested:
                return
            # No client can be dispatched now. The context has reaped the
            # old namespace and the same owner lease still excludes peers.
            prepared = prepare_serving_update(runtime, owner, cutover, staged, binding=options["binding"],
                                              credential=options["credential"], record_id=options["record_id"],
                                              content_sha256=options["content_sha256"])
            if not prepared:
                print("scheduled update trial refused; resuming the current service", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    enroll = sub.add_parser("enroll", help="create a new private SQLite deployment")
    schedule = sub.add_parser("schedule", help="schedule an explicit release for a cleanly stopped deployment")
    for cmd in (enroll, schedule, sub.add_parser("serve", help="own an enrolled deployment in the foreground")):
        cmd.add_argument("--state", type=Path, required=True)
    enroll.add_argument("--port", type=int, required=True)
    enroll.add_argument("--current", required=True)
    for cmd in (enroll, schedule):
        cmd.add_argument("--target", required=cmd is schedule)
        cmd.add_argument("--not-before", type=int, required=cmd is schedule, help="UTC Unix timestamp in seconds")
    args = parser.parse_args(argv)
    try:
        if args.mode == "enroll":
            _enroll(args.state, args.port, args.current, args.target, args.not_before)
        elif args.mode == "schedule":
            _schedule(args.state, args.target, args.not_before)
        else:
            _serve(args.state)
    except (JournalError, OwnershipError, SupervisorError, UpdateError, OSError, ValueError, TypeError,
            KeyError, sqlite3.Error, subprocess.TimeoutExpired, RecursionError):
        print("managed SQLite command refused; inspect the private deployment before retrying", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
