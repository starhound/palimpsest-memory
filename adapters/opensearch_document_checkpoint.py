"""Durable operator-side Git sync journal on one POSIX filesystem."""
from __future__ import annotations

import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from uuid import uuid4

from palimpsest.knowledge_git import OID_RE

_MAX_BYTES = 2048
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_OPEN = os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK


@dataclass(frozen=True)
class GitSyncCheckpoint:
    binding: str
    base: str | None
    target: str
    plan: str
    phase: str


@dataclass(frozen=True)
class _CompletedGitSyncReceipt:
    # This tuple identifies a verified plan, not an individual invocation.
    binding: str
    base: str | None
    target: str
    plan: str


_HISTORY_VERSION = 1
_MAX_RECEIPTS = 4


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _receipt(record):
    return _CompletedGitSyncReceipt(record.binding, record.base, record.target, record.plan)


def _validate_identity(record):
    if (not _DIGEST.fullmatch(record.binding) or not _DIGEST.fullmatch(record.plan)
            or (record.base is not None and not OID_RE.fullmatch(record.base))
            or not OID_RE.fullmatch(record.target)):
        raise ValueError()


def _decode_history(data, binding):
    """Decode either format without inferring receipts from pending work."""
    try:
        if len(data) > _MAX_BYTES:
            raise ValueError()
        obj = json.loads(data, object_pairs_hook=_unique_object)
        if not isinstance(obj, dict):
            raise ValueError()
        if "version" in obj:
            if (obj.keys() != {"version", "active", "completed"}
                    or type(obj["version"]) is not int or obj["version"] != _HISTORY_VERSION
                    or not isinstance(obj["completed"], list) or len(obj["completed"]) > _MAX_RECEIPTS):
                raise ValueError()
            active = GitSyncCheckpoint(**obj["active"])
            completed = tuple(_CompletedGitSyncReceipt(**item) for item in obj["completed"])
        else:
            active = GitSyncCheckpoint(**obj)
            completed = (_receipt(active),) if active.phase == "confirmed" else ()
        _validate_identity(active)
        for receipt in completed:
            _validate_identity(receipt)
        # Confirmation appends the active receipt at the tail. Membership alone
        # would let an older retained receipt masquerade as the current plan.
        if (active.phase not in ("pending", "confirmed") or len(set(completed)) != len(completed)
                or (active.phase == "confirmed" and (not completed or completed[-1] != _receipt(active)))):
            raise ValueError()
    except (TypeError, ValueError, RecursionError):
        raise ValueError("invalid Git sync checkpoint; operator reconciliation required") from None
    if active.binding != binding or any(receipt.binding != binding for receipt in completed):
        raise ValueError("Git sync checkpoint does not match the configured source or index identity")
    return active, completed


def _encode_history(active, completed):
    """Serialize a validated envelope only; do not persist it."""
    if len(completed) > _MAX_RECEIPTS:
        raise ValueError("too many Git sync receipts")
    obj = {"version": _HISTORY_VERSION, "active": asdict(active),
           "completed": [asdict(receipt) for receipt in completed]}
    data = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
    _decode_history(data, active.binding)
    return data


def _private(info, kind):
    return (kind(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)


def _private_file(fd):
    info = os.fstat(fd)
    if not _private(info, stat.S_ISREG) or info.st_nlink != 1:
        raise ValueError("Git sync state files must be private, regular files owned by the maintainer")


class _Journal:
    def __init__(self, directory, name, binding, history):
        self.history = history
        self.directory = directory
        self.name = name
        self.binding = binding

    def _read_slot(self):
        try:
            fd = os.open(self.name, os.O_RDONLY | _OPEN, dir_fd=self.directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            _private_file(stream.fileno())
            return stream.read(_MAX_BYTES + 1)

    def completed_history(self) -> tuple[_CompletedGitSyncReceipt, ...]:
        """Read retained receipts under the stable lock, not live index state."""
        data = self._read_slot()
        if data is None:
            return ()
        _, completed = _decode_history(data, self.binding)
        if completed:
            # A visible replacement may outlive a failed directory fsync.
            os.fsync(self.directory)
        return completed

    def read(self, *, durable_confirmation=False):
        data = self._read_slot()
        record = self._decode_active(data)
        if durable_confirmation and record is not None and record.phase == "confirmed":
            # A failed directory fsync can leave the confirmed rename visible.
            # Do not let a retry replace it until that rename is durable.
            os.fsync(self.directory)
        return record

    def _decode_active(self, data):
        if data is None:
            return None
        if self.history:
            return _decode_history(data, self.binding)[0]
        try:
            record = GitSyncCheckpoint(**json.loads(data)) if len(data) <= _MAX_BYTES else None
            if (record is None or record.phase not in ("pending", "confirmed")
                    or not _DIGEST.fullmatch(record.binding) or not _DIGEST.fullmatch(record.plan)
                    or (record.base is not None and not OID_RE.fullmatch(record.base))
                    or not OID_RE.fullmatch(record.target)):
                raise ValueError()
        except (TypeError, ValueError, RecursionError):
            raise ValueError("invalid Git sync checkpoint; operator reconciliation required") from None
        if record.binding != self.binding:
            raise ValueError("Git sync checkpoint does not match the configured source or index identity")
        return record

    def completed_receipt(self) -> _CompletedGitSyncReceipt | None:
        """Read only the current confirmed slot under the maintainer lock.

        Pending work (including replay) hides the previous completion. This is
        not history or a claim that the live index still matches the plan.
        """
        data = self._read_slot()
        if data is None:
            return None
        record, _ = _decode_history(data, self.binding)
        if record.phase != "confirmed":
            return None
        # A prior replace may be visible even if its directory fsync failed.
        os.fsync(self.directory)
        return _CompletedGitSyncReceipt(record.binding, record.base, record.target, record.plan)

    def save(self, record):
        if self.history:
            data = self._read_slot()
            active, completed = (None, ()) if data is None else _decode_history(data, self.binding)
            receipt = _receipt(record)
            if record.phase == "confirmed":
                if active != GitSyncCheckpoint(record.binding, record.base, record.target, record.plan, "pending"):
                    raise ValueError("Git sync confirmation requires the matching pending plan")
                completed = (*tuple(item for item in completed if item != receipt), receipt)[-_MAX_RECEIPTS:]
            elif active is not None and active.phase == "pending" and record != active:
                raise ValueError("pending Git sync requires an exact plan retry")
            elif active is not None and active.phase == "confirmed" and record.base != active.target:
                if receipt != _receipt(active):
                    raise ValueError("Git sync must advance from the confirmed target or retry its exact plan")
            payload = _encode_history(record, completed)
            _decode_history(payload, self.binding)
        else:
            self.read()  # Refuse to overwrite an upgraded or invalid slot.
            payload = json.dumps(asdict(record), sort_keys=True).encode("ascii") + b"\n"
        temp = f".{self.name}.{uuid4().hex}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN, 0o600, dir_fd=self.directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.name, src_dir_fd=self.directory, dst_dir_fd=self.directory)
            os.fsync(self.directory)
        finally:
            try:
                os.unlink(temp, dir_fd=self.directory)
            except FileNotFoundError:
                pass
        if self._read_slot() != payload:
            raise RuntimeError("Git sync checkpoint was not confirmed by readback")
        self.read()


@contextmanager
def maintain_git_sync(state_dir, index, binding, *, history=False, require_existing_lock=False):
    """Lock the stable index slot, not the replaceable checkpoint inode."""
    import fcntl

    # An index UUID, source ID, config revision or ref change must not allocate
    # a fresh slot and hide an earlier pending record for this concrete name.
    slot = sha256(index.encode("ascii")).hexdigest()
    directory = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | _OPEN)
    try:
        if not _private(os.fstat(directory), stat.S_ISDIR):
            raise ValueError("Git sync state directory must be private and owned by the maintainer")
        # MCP readers use the same stable lock but must never create it.
        lock_flags = os.O_RDONLY if require_existing_lock else os.O_RDWR | os.O_CREAT
        lock = os.open(slot + ".lock", lock_flags | _OPEN, 0o600, dir_fd=directory)
        try:
            _private_file(lock)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("another maintainer holds the Git sync lock") from None
            yield _Journal(directory, slot + ".json", binding, history)
        finally:
            os.close(lock)
    finally:
        os.close(directory)
