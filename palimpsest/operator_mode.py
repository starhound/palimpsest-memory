"""Private operator-owned service mode configuration, separate from Store data."""

from __future__ import annotations

import fcntl
import json
import math
import os
import secrets
import sqlite3
import stat
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from contracts.operations import ContractError, IdempotencyConflict

SCHEMA_VERSION = "operator-service-mode-v1"
NORMAL = "normal"
DEGRADED_READ_ONLY = "degraded_read_only"
MODES = frozenset({NORMAL, DEGRADED_READ_ONLY})
MAX_FILE_BYTES = 32_768
MAX_REASON_CHARS = 512
MAX_EVENTS = 12


class ModeConflict(IdempotencyConflict):
    code = "service_mode_conflict"
    status = 409


def default_path(database_path: str | Path) -> Path:
    return Path(str(database_path) + ".service-mode.json")


def _refuse() -> None:
    raise ContractError(
        "operator mode configuration is unsafe or invalid", code="service_mode_invalid"
    )


def configurable(path: str | Path) -> bool:
    """Whether this directory can hold an authoritative operator fence."""
    try:
        info = Path(path).parent.resolve(strict=True).stat()
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and not stat.S_IMODE(info.st_mode) & 0o022
    )


def _unconfigured_unprotected(path: Path) -> bool:
    # Preserve ordinary Store use in shared project directories. Such a location
    # cannot enable operator mode: configure() still requires a protected parent.
    # Existing state or a lock is never ignored, even in an unsupported directory.
    return (
        not configurable(path)
        and not os.path.lexists(path)
        and not os.path.lexists(str(path) + ".lock")
    )


def _validate_directory(path: Path) -> None:
    parent = path.parent.resolve(strict=True)
    info = parent.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o022
    ):
        _refuse()


def _read_file(path: Path) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        _refuse()
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            _refuse()
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            _refuse()
        return raw
    finally:
        os.close(fd)


def empty_state() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "desired_mode": NORMAL,
        "reason": None,
        "changed_at": None,
        "actor": None,
        "events": [],
    }


def _safe_text(value, maximum):
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= maximum
        and not any(ord(char) < 32 and char != "\t" for char in value)
    )


def _parse(raw: bytes) -> dict:
    try:

        def unique_object(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    _refuse()
                value[key] = item
            return value

        value = json.loads(raw, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError):
        _refuse()
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "schema_version",
            "revision",
            "desired_mode",
            "reason",
            "changed_at",
            "actor",
            "events",
        }
        or value.get("schema_version") != SCHEMA_VERSION
        or type(value.get("revision")) is not int
        or value["revision"] < 0
        or value.get("desired_mode") not in MODES
        or not isinstance(value.get("events"), list)
        or len(value["events"]) > MAX_EVENTS
    ):
        _refuse()
    if value["revision"] == 0:
        if (
            any(value[key] is not None for key in ("reason", "changed_at", "actor"))
            or value["events"]
        ):
            _refuse()
    else:
        if (
            not _safe_text(value.get("reason"), MAX_REASON_CHARS)
            or not value["reason"].strip()
            or not isinstance(value.get("changed_at"), str)
            or not isinstance(value.get("actor"), dict)
            or set(value["actor"]) != {"agent", "deployment", "workspace"}
            or any(not _safe_text(part, 128) for part in value["actor"].values())
        ):
            _refuse()
        if not value["events"]:
            _refuse()
        previous_revision = None
        for event in value["events"]:
            if (
                not isinstance(event, dict)
                or set(event)
                != {"revision", "desired_mode", "reason", "changed_at", "actor"}
                or type(event.get("revision")) is not int
                or event["revision"] < 1
                or event["desired_mode"] not in MODES
                or not _safe_text(event.get("reason"), MAX_REASON_CHARS)
                or not event["reason"].strip()
                or not isinstance(event.get("changed_at"), str)
                or not isinstance(event.get("actor"), dict)
                or set(event["actor"]) != {"agent", "deployment", "workspace"}
                or any(not _safe_text(part, 128) for part in event["actor"].values())
                or (
                    previous_revision is not None
                    and event["revision"] != previous_revision + 1
                )
            ):
                _refuse()
            previous_revision = event["revision"]
        last = value["events"][-1]
        if (
            last["revision"] != value["revision"]
            or last["desired_mode"] != value["desired_mode"]
            or last["reason"] != value["reason"]
            or last["changed_at"] != value["changed_at"]
            or last["actor"] != value["actor"]
        ):
            _refuse()
    return value


def read(path: str | Path, *, allow_missing_parent: bool = False) -> dict:
    """Read sidecar state without creating files, directories, or locks."""
    target = Path(path).absolute()
    if not target.parent.exists():
        if allow_missing_parent:
            return empty_state()
        _refuse()
    target = target.parent.resolve(strict=True) / target.name
    if _unconfigured_unprotected(target):
        return empty_state()
    _validate_directory(target)
    raw = _read_file(target)
    if raw is None:
        return empty_state()
    return _parse(raw)


@contextmanager
def _lock(path: Path, *, exclusive=True, deadline=None, require_existing=False):
    lock_path = Path(str(path) + ".lock")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if not require_existing:
        flags |= os.O_CREAT
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError:
        _refuse()
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            _refuse()
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if deadline is None:
            fcntl.flock(fd, operation)
        else:
            while True:
                remaining = deadline - time.monotonic()
                if not math.isfinite(remaining) or remaining <= 0:
                    raise sqlite3.OperationalError("database is locked")
                try:
                    fcntl.flock(fd, operation | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(min(0.01, remaining))
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def writer_lease(path: str | Path, *, deadline=None):
    """Serialize an admitted Store write against operator mode changes.

    The shared lock is held through the Store transaction's commit. A mode
    transition takes the exclusive lock, so it waits for admitted writes and
    fences every subsequent writer across processes.
    """
    target = Path(path).absolute()
    if not target.parent.exists():
        _refuse()
    target = target.parent.resolve(strict=True) / target.name
    if _unconfigured_unprotected(target):
        yield empty_state()
        return
    _validate_directory(target)
    with _lock(target, exclusive=False, deadline=deadline):
        raw = _read_file(target)
        state = _parse(raw) if raw is not None else empty_state()
        if state["desired_mode"] == DEGRADED_READ_ONLY:
            from .service import DegradedReadOnlyError

            raise DegradedReadOnlyError(
                "writes are disabled by the current operator service mode"
            )
        yield state


def _write_atomic(path: Path, value: dict) -> None:
    rendered = (
        json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    if len(rendered) > MAX_FILE_BYTES:
        _refuse()
    temp = Path(str(path) + ".tmp-" + secrets.token_hex(8))
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(rendered)
            stream.flush()
            os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.replace(temp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def configure(
    path: str | Path,
    *,
    desired_mode: str,
    reason: str,
    expected_revision: int,
    principal,
    deadline=None,
) -> dict:
    if desired_mode not in MODES:
        raise ContractError("invalid service mode", code="invalid_request")
    if not _safe_text(reason, MAX_REASON_CHARS) or not reason.strip():
        raise ContractError(
            "a bounded operator reason is required", code="invalid_request"
        )
    if type(expected_revision) is not int or expected_revision < 0:
        raise ContractError(
            "expected_revision must be a non-negative integer", code="invalid_request"
        )
    target = Path(path).absolute()
    target = target.parent.resolve(strict=True) / target.name
    _validate_directory(target)
    with _lock(target, deadline=deadline):
        raw = _read_file(target)
        if raw is not None:
            current = _parse(raw)
        else:
            current = empty_state()
        if current["revision"] != expected_revision:
            raise ModeConflict("service mode revision changed")
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        actor = {
            "agent": principal.agent,
            "deployment": principal.deployment,
            "workspace": principal.workspace,
        }
        if any(not _safe_text(part, 128) for part in actor.values()):
            raise ContractError(
                "administrator identity is invalid for mode audit",
                code="invalid_request",
            )
        event = {
            "revision": current["revision"] + 1,
            "desired_mode": desired_mode,
            "reason": reason.strip(),
            "changed_at": now,
            "actor": actor,
        }
        updated = {
            "schema_version": SCHEMA_VERSION,
            "revision": event["revision"],
            "desired_mode": desired_mode,
            "reason": event["reason"],
            "changed_at": now,
            "actor": actor,
            "events": (current["events"] + [event])[-MAX_EVENTS:],
        }
        _write_atomic(target, updated)
    return updated


@contextmanager
def hold_read_only(path: str | Path, *, expected_revision: int, deadline: float):
    """Pin an already configured read-only revision against a mode change."""
    target = Path(path).absolute()
    _validate_directory(target)
    with _lock(target, deadline=deadline, require_existing=True):
        state = read(target)
        if state["revision"] != expected_revision or state["desired_mode"] != DEGRADED_READ_ONLY:
            raise ModeConflict("expected read-only service mode revision changed")
        yield
