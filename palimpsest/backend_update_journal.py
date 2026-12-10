"""Internal durable runtime selection, separate from the SQLite authority.

Use only on a private, stable local filesystem owned exclusively by the
supervisor UID. The journal never takes a database path or launches a runtime.
"""
from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from palimpsest.backend_supervisor import SupervisorError, _validate_parent

_TOKEN = re.compile(r"[0-9a-f]{64}\Z")
_SCHEMA = """CREATE TABLE journal (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    active TEXT NOT NULL, previous TEXT, candidate TEXT,
    phase TEXT NOT NULL, not_before INTEGER
)"""
_FIELDS = ("active", "previous", "candidate", "phase", "not_before")


class JournalError(RuntimeError):
    """Journal is unsafe, corrupt, busy, or transition is invalid."""


def _token(value):
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


def _epoch(value):
    return type(value) is int and 0 < value <= 2**63 - 1


def _validate(state):
    active, previous, candidate, phase, due = (state[key] for key in _FIELDS)
    if phase == "idle":
        valid = previous is None and candidate is None and due is None
    elif phase in ("scheduled", "switched", "rolling_back"):
        selected = candidate if phase == "switched" else previous
        valid = _token(previous) and _token(candidate) and previous != candidate and active == selected and _epoch(due)
    else:
        valid = False
    if not valid or not _token(active):
        raise JournalError("corrupt cutover journal state")
    return state


def _private_file(info):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise JournalError("unsafe cutover journal file")


def _sync_dir(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@contextmanager
def _open_state(root, initial):
    root = Path(root).absolute()
    if root != root.resolve() or root == root.parent:
        raise JournalError("cutover journal path must be canonical")
    with ExitStack() as resources:
        try:
            if initial is not None:
                _validate_parent(root.parent)
                root.mkdir(mode=0o700)
            _validate_parent(root)
            flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR
            lock_fd = os.open(root / "lock", flags | (os.O_CREAT | os.O_EXCL if initial is not None else 0), 0o600)
            resources.callback(os.close, lock_fd)
            _private_file(os.fstat(lock_fd))
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise JournalError("cutover journal is locked") from exc
            db_path = root / "journal.sqlite3"
            if initial is not None:
                created = os.open(db_path, flags | os.O_CREAT | os.O_EXCL, 0o600)
                os.close(created)
            db_fd = os.open(db_path, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
            try:
                _private_file(os.fstat(db_fd))
                if initial is None:
                    header = os.read(db_fd, 20)
                    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
                        raise JournalError("cutover journal requires a rollback-journal SQLite header")
            finally:
                os.close(db_fd)
            for suffix in ("-wal", "-shm"):
                if os.path.lexists(str(db_path) + suffix):
                    raise JournalError("cutover journal refuses WAL state")
            pending = Path(str(db_path) + "-journal")
            if os.path.lexists(pending):
                _private_file(pending.lstat())
            db = sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=1, isolation_level=None)
            resources.callback(db.close)
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise JournalError("cutover journal requires DELETE journal mode")
            db.execute("PRAGMA synchronous=EXTRA")
            if db.execute("PRAGMA synchronous").fetchone() != (3,):
                raise JournalError("EXTRA cutover journal durability is unavailable")
            if initial is not None:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
                db.execute("INSERT INTO journal VALUES (1, ?, NULL, NULL, 'idle', NULL)", (initial,))
                db.commit()
                os.fsync(lock_fd)
                _sync_dir(root)
                _sync_dir(root.parent)
            if db.execute("SELECT type, name, sql FROM sqlite_schema").fetchall() != [("table", "journal", _SCHEMA)]:
                raise JournalError("unrecognized cutover journal schema")
            journal = CutoverJournal(db)
            journal.state()
        except (OSError, sqlite3.Error, SupervisorError) as exc:
            raise JournalError("cannot open a private cutover journal") from exc
        yield journal


class CutoverJournal:
    """Store the runtime pointer and recovery phase in the same transaction."""

    def __init__(self, db):
        self._db = db
        self._uncertain = False

    @classmethod
    def create(cls, root, active):
        if not _token(active):
            raise JournalError("invalid active release digest")
        return _open_state(root, active)

    @classmethod
    def open(cls, root):
        return _open_state(root, None)

    def state(self):
        if self._uncertain:
            raise JournalError("cutover journal outcome uncertain; close and recover before starting a runtime")
        try:
            rows = self._db.execute("SELECT singleton, active, previous, candidate, phase, not_before FROM journal LIMIT 2").fetchall()
        except sqlite3.Error as exc:
            raise JournalError("cannot read cutover journal") from exc
        if len(rows) != 1 or rows[0][0] != 1:
            raise JournalError("corrupt cutover journal singleton")
        return _validate(dict(zip(_FIELDS, rows[0][1:])))

    def _write(self, **state):
        _validate(state)
        self._uncertain = True
        try:
            self._db.execute("BEGIN IMMEDIATE")
            changed = self._db.execute(
                "UPDATE journal SET active=?, previous=?, candidate=?, phase=?, not_before=? WHERE singleton=1",
                tuple(state[key] for key in _FIELDS),
            ).rowcount
            if changed != 1:
                raise JournalError("corrupt cutover journal singleton")
            self._db.commit()
            self._uncertain = False
            if self.state() != state:
                raise JournalError("cutover journal readback mismatch")
        except BaseException as exc:
            self._uncertain = True
            if isinstance(exc, sqlite3.Error):
                raise JournalError("cutover journal update uncertain; close and recover") from exc
            raise

    def schedule(self, candidate, *, not_before):
        state = self.state()
        if state["phase"] != "idle":
            raise JournalError("schedule requires idle cutover state")
        if not _token(candidate) or not _epoch(not_before):
            raise JournalError("invalid cutover schedule")
        if candidate == state["active"]:
            return False
        self._write(active=state["active"], previous=state["active"], candidate=candidate,
                    phase="scheduled", not_before=not_before)
        return True

    def switch(self, *, now):
        if not _epoch(now):
            raise JournalError("invalid cutover clock")
        state = self.state()
        if state["phase"] == "idle":
            return False
        if state["phase"] != "scheduled":
            raise JournalError("switch requires scheduled cutover state")
        if now < state["not_before"]:
            return False
        self._write(**(state | {"active": state["candidate"], "phase": "switched"}))
        return True

    def begin_rollback(self):
        state = self.state()
        if state["phase"] == "rolling_back":
            return
        if state["phase"] != "switched":
            raise JournalError("rollback requires switched cutover state")
        self._write(**(state | {"active": state["previous"], "phase": "rolling_back"}))

    def finish_rollback(self):
        self._finish("rolling_back")

    def commit(self):
        self._finish("switched")

    def _finish(self, phase):
        state = self.state()
        if state["phase"] != phase:
            raise JournalError(f"completion requires {phase} cutover state")
        self._write(active=state["active"], previous=None, candidate=None, phase="idle", not_before=None)
