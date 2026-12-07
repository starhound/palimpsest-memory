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


def _private(info, kind):
    return (kind(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)


def _private_file(fd):
    info = os.fstat(fd)
    if not _private(info, stat.S_ISREG) or info.st_nlink != 1:
        raise ValueError("Git sync state files must be private, regular files owned by the maintainer")


class _Journal:
    def __init__(self, directory, name, binding):
        self.directory = directory
        self.name = name
        self.binding = binding

    def read(self):
        try:
            fd = os.open(self.name, os.O_RDONLY | _OPEN, dir_fd=self.directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            _private_file(stream.fileno())
            data = stream.read(_MAX_BYTES + 1)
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
        record = self.read()
        if record is None or record.phase != "confirmed":
            return None
        # A prior replace may be visible even if its directory fsync failed.
        os.fsync(self.directory)
        return _CompletedGitSyncReceipt(record.binding, record.base, record.target, record.plan)

    def save(self, record):
        temp = f".{self.name}.{uuid4().hex}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN, 0o600, dir_fd=self.directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(asdict(record), sort_keys=True).encode("ascii") + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.name, src_dir_fd=self.directory, dst_dir_fd=self.directory)
            os.fsync(self.directory)
        finally:
            try:
                os.unlink(temp, dir_fd=self.directory)
            except FileNotFoundError:
                pass
        if self.read() != record:
            raise RuntimeError("Git sync checkpoint was not confirmed by readback")


@contextmanager
def maintain_git_sync(state_dir, index, binding):
    """Lock the stable index slot, not the replaceable checkpoint inode."""
    import fcntl

    # An index UUID, source ID, config revision or ref change must not allocate
    # a fresh slot and hide an earlier pending record for this concrete name.
    slot = sha256(index.encode("ascii")).hexdigest()
    directory = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | _OPEN)
    try:
        if not _private(os.fstat(directory), stat.S_ISDIR):
            raise ValueError("Git sync state directory must be private and owned by the maintainer")
        lock = os.open(slot + ".lock", os.O_RDWR | os.O_CREAT | _OPEN, 0o600, dir_fd=directory)
        try:
            _private_file(lock)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("another maintainer holds the Git sync lock") from None
            yield _Journal(directory, slot + ".json", binding)
        finally:
            os.close(lock)
    finally:
        os.close(directory)
