"""Durable writable-trial ownership; unresolved owners are never auto-reclaimed."""
from __future__ import annotations

import fcntl
import os
import secrets
import sqlite3
from contextlib import ExitStack, contextmanager
from pathlib import Path

from palimpsest.backend_supervisor import SupervisorError, _validate_parent
from palimpsest.backend_update_journal import JournalError, _private_file, _sync_dir, _token

_SCHEMA = "CREATE TABLE owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), binding TEXT NOT NULL, pending TEXT)"


class OwnershipError(RuntimeError):
    """There is no proven exclusive, inactive writable-trial owner."""


@contextmanager
def reserve_writable_trial(directory, *, binding):
    """Persist a non-reclaimable reservation before yielding a process permit.

    The caller must invoke the yielded receipt callback only after all owned
    namespace init pidfds report exit and their wrappers have been reaped. On
    exceptions, a crash, or a missed receipt, subsequent starts fail closed.
    The control path must belong to the dedicated supervised UID.
    """
    if not _token(binding):
        raise OwnershipError("writable-trial authority and configuration binding is required")
    path = Path(directory).absolute()
    if path != path.resolve():
        raise OwnershipError("writable-trial ownership path is not canonical")
    with ExitStack() as stack:
        try:
            _validate_parent(path.parent)
            try:
                path.mkdir(mode=0o700)
                new = True
            except FileExistsError:
                new = False
            _validate_parent(path)
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            lock = os.open(path / "lock", flags | (os.O_CREAT | os.O_EXCL if new else 0), 0o600)
            stack.callback(os.close, lock)
            _private_file(os.fstat(lock))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OwnershipError("competing writable-trial owner") from exc
            db_path = path / "ownership.sqlite3"
            fd = os.open(db_path, flags | (os.O_CREAT | os.O_EXCL if new else 0), 0o600)
            try:
                _private_file(os.fstat(fd))
                if not new:
                    header = os.read(fd, 20)
                    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
                        raise OwnershipError("invalid writable-trial ledger header")
            finally:
                os.close(fd)
            for suffix in ("-journal", "-shm", "-wal"):
                sidecar = Path(str(db_path) + suffix)
                if os.path.lexists(sidecar):
                    # An interrupted ledger write is never sufficient proof to
                    # authorize a new writable process, even if SQL can recover.
                    raise OwnershipError("unresolved writable-trial ledger transaction")
            db = sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=1, isolation_level=None)
            stack.callback(db.close)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=EXTRA")
            if (db.execute("PRAGMA synchronous").fetchone() != (3,)
                    or db.execute("PRAGMA journal_mode").fetchone() != ("delete",)):
                raise OwnershipError("required writable-trial journal durability is unavailable")
            db.execute("BEGIN IMMEDIATE")
            if new:
                db.execute(_SCHEMA)
                db.execute("INSERT INTO owner VALUES (1, ?, NULL)", (binding,))
            if db.execute("SELECT type,name,sql FROM sqlite_schema").fetchall() != [("table", "owner", _SCHEMA)]:
                raise OwnershipError("invalid writable-trial owner ledger schema")
            if db.execute("SELECT singleton,binding,pending FROM owner LIMIT 2").fetchall() != [(1, binding, None)]:
                raise OwnershipError("unresolved or differently bound writable-trial owner")
            token = secrets.token_hex(32)
            db.execute("UPDATE owner SET pending=? WHERE singleton=1", (token,))
            db.commit()
            if new:
                os.fsync(lock)
                _sync_dir(path)
                _sync_dir(path.parent)
            if db.execute("SELECT pending FROM owner").fetchall() != [(token,)]:
                raise OwnershipError("writable-trial reservation readback failed")
        except (OSError, sqlite3.Error, SupervisorError, JournalError) as exc:
            raise OwnershipError("cannot durably reserve the writable-trial owner") from exc

        def reaped():
            # Private callback belonging to the in-process owner; this is not a
            # public recovery API or acceptance of a caller-supplied PID.
            try:
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute("UPDATE owner SET pending=NULL WHERE singleton=1 AND pending=?", (token,)).rowcount
                if changed != 1:
                    raise OwnershipError("writable-trial reaping receipt does not match the reservation")
                db.commit()
            except sqlite3.Error as exc:
                raise OwnershipError("writable-trial reaping receipt was not confirmed") from exc

        yield reaped
