"""Atomically bind an active service generation to its client-admission phase."""
from __future__ import annotations

import fcntl
import os
import sqlite3
from contextlib import ExitStack, contextmanager
from pathlib import Path

from palimpsest.backend_supervisor import SupervisorError, _validate_parent
from palimpsest.backend_update_journal import (
    JournalError,
    _epoch,
    _private_file,
    _sync_dir,
    _token,
)

_SCHEMA = ("CREATE TABLE generation (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
           "binding TEXT NOT NULL, active TEXT NOT NULL, previous TEXT, candidate TEXT, phase TEXT NOT NULL)")
_LAUNCH_SCHEMA = ("CREATE TABLE launch (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                  "generation TEXT NOT NULL, boot TEXT, pid INTEGER)")
_SCHEDULE_SCHEMA = ("CREATE TABLE schedule (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                    "active TEXT NOT NULL, target TEXT NOT NULL, due INTEGER NOT NULL, "
                    "started INTEGER NOT NULL CHECK(started IN (0,1)))")
_KEYS = ("active", "previous", "candidate", "phase")


@contextmanager
def _journal(root, binding, initial):
    if not _token(binding) or (initial is not None and not _token(initial)):
        raise JournalError("generation digests must be lowercase SHA256")
    root = Path(root).absolute()
    if root != root.resolve():
        raise JournalError("generation journal path must be canonical")
    with ExitStack() as stack:
        try:
            if initial is not None:
                _validate_parent(root.parent)
                root.mkdir(mode=0o700)
            _validate_parent(root)
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            creation = os.O_CREAT | os.O_EXCL if initial is not None else 0
            lock = os.open(root / "generation.lock", flags | creation, 0o600)
            stack.callback(os.close, lock)
            _private_file(os.fstat(lock))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise JournalError("generation journal is already owned") from exc
            path = root / "generation.sqlite3"
            fd = os.open(path, flags | creation, 0o600)
            try:
                _private_file(os.fstat(fd))
                if initial is None:
                    header = os.read(fd, 20)
                    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
                        raise JournalError("invalid generation journal header")
            finally:
                os.close(fd)
            for suffix in ("-wal", "-shm", "-journal"):
                if os.path.lexists(str(path) + suffix):
                    # Do not convert an ambiguous admission transaction into
                    # permission to start the previous generation on recovery.
                    raise JournalError("unresolved generation journal transaction")
            db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1, isolation_level=None)
            stack.callback(db.close)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=EXTRA")
            if db.execute("PRAGMA synchronous").fetchone() != (3,) or db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise JournalError("required generation journal durability unavailable")
            if initial is not None:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
                db.execute(_LAUNCH_SCHEMA)
                db.execute("INSERT INTO generation VALUES (1, ?, ?, NULL, NULL, 'idle')", (binding, initial))
                db.commit()
                os.fsync(lock)
                _sync_dir(root)
                _sync_dir(root.parent)
            base = [("table", "generation", _SCHEMA), ("table", "launch", _LAUNCH_SCHEMA)]
            scheduled = base + [("table", "schedule", _SCHEDULE_SCHEMA)]
            schema = db.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY name").fetchall()
            if schema not in (base, scheduled):
                raise JournalError("invalid generation journal schema")
            journal = GenerationJournal(db, binding, schema == scheduled)
            journal.schedule()
        except (OSError, sqlite3.Error, SupervisorError) as exc:
            raise JournalError("cannot exclusively open generation journal") from exc
        yield journal


class GenerationJournal:
    def __init__(self, db, binding, has_schedule=False):
        self._has_schedule = has_schedule
        self._db = db
        self._binding = binding
        self._uncertain = False

    @classmethod
    def create(cls, root, *, binding, active):
        if not _token(active):
            raise JournalError("invalid active generation digest")
        return _journal(root, binding, active)

    @classmethod
    def open(cls, root, *, binding):
        return _journal(root, binding, None)

    def state(self):
        if self._uncertain:
            raise JournalError("generation transition uncertain; reopen before recovery")
        rows = self._db.execute("SELECT singleton,binding,active,previous,candidate,phase FROM generation LIMIT 2").fetchall()
        if len(rows) != 1 or rows[0][:2] != (1, self._binding):
            raise JournalError("generation ownership binding mismatch")
        active, previous, candidate, phase = rows[0][2:]
        if phase == "idle":
            ok = previous is None and candidate is None
        elif phase in ("prepared", "selected", "admitted"):
            ok = (_token(previous) and _token(candidate) and previous != candidate
                  and active == (previous if phase == "prepared" else candidate))
        else:
            ok = False
        if not ok or not _token(active):
            raise JournalError("invalid generation journal state")
        return dict(zip(_KEYS, rows[0][2:], strict=True))

    def launch(self):
        if self._uncertain:
            raise JournalError("generation transition uncertain; reopen before recovery")
        rows = self._db.execute("SELECT singleton,generation,boot,pid FROM launch LIMIT 2").fetchall()
        if not rows:
            return None
        key, generation, boot, pid = rows[0]
        if (len(rows) != 1 or key != 1 or not _token(generation)
                or (boot is None and pid is not None)
                or (boot is not None and (not _token(boot) or type(pid) is not int or not 1 < pid < 2**31))):
            raise JournalError("invalid generation launch evidence")
        return generation, boot, pid

    def begin_launch(self, generation):
        if self.launch() is not None or self.state()["active"] != generation or self.update_started():
            raise JournalError("cannot reserve generation launch")
        self._commit("INSERT INTO launch VALUES (1, ?, NULL, NULL)", (generation,))
        self._confirm_launch((generation, None, None))

    def identify_launch(self, generation, boot, pid):
        if self.launch() != (generation, None, None) or not _token(boot) or type(pid) is not int or not 1 < pid < 2**31:
            raise JournalError("namespace does not match pending generation launch")
        self._commit("UPDATE launch SET boot=?,pid=? WHERE singleton=1", (boot, pid))
        self._confirm_launch((generation, boot, pid))

    def clear_launch(self, generation):
        current = self.launch()
        if current is None or current[0] != generation or current[1] is None:
            raise JournalError("namespace exit does not match pending generation launch")
        self._commit("DELETE FROM launch WHERE singleton=1", ())
        self._confirm_launch(None)

    def _confirm_launch(self, expected):
        try:
            if self.launch() != expected:
                raise JournalError("generation launch readback mismatch")
        except BaseException:
            self._uncertain = True
            raise

    def _commit(self, sql, args, *, consume=False, create_schedule=False):
        self._uncertain = True
        try:
            self._db.execute("BEGIN IMMEDIATE")
            if create_schedule:
                self._db.execute(_SCHEDULE_SCHEMA)
            if self._db.execute(sql, args).rowcount != 1:
                raise JournalError("generation transition did not affect the bound row")
            if consume and self._db.execute("DELETE FROM schedule WHERE singleton=1").rowcount != 1:
                raise JournalError("generation transition did not consume the bound schedule")
            self._db.commit()
            self._has_schedule |= create_schedule
            self._uncertain = False
        except sqlite3.Error as exc:
            raise JournalError("generation transition outcome uncertain") from exc

    def _write(self, state, *, consume=False):
        self._commit("UPDATE generation SET active=?,previous=?,candidate=?,phase=? WHERE singleton=1",
                     tuple(state[k] for k in _KEYS), consume=consume)
        try:
            if self.state() != state:
                raise JournalError("generation transition readback mismatch")
        except BaseException:
            self._uncertain = True
            raise

    def _schedule_row(self):
        state = self.state()
        if not self._has_schedule:
            return None
        rows = self._db.execute("SELECT singleton,active,target,due,started FROM schedule LIMIT 2").fetchall()
        if not rows:
            return None
        key, active, target, due, started = rows[0]
        if (len(rows) != 1 or key != 1 or state["phase"] != "idle" or active != state["active"]
                or not isinstance(target, str) or not 0 < len(target) <= 64 or not _epoch(due)
                or type(started) is not int or started not in (0, 1)):
            raise JournalError("invalid bound generation schedule")
        return (active, target, due), bool(started)

    def schedule(self):
        row = self._schedule_row()
        return row[0] if row else None

    def update_started(self):
        row = self._schedule_row()
        return row is not None and row[1]

    def begin_update(self, expected):
        if expected is None or self._schedule_row() != (expected, False) or self.launch() is not None:
            raise JournalError("generation schedule or namespace is unresolved")
        self._commit("UPDATE schedule SET started=1 WHERE singleton=1 AND started=0", ())
        if self._schedule_row() != (expected, True):
            self._uncertain = True
            raise JournalError("generation update intent readback mismatch")

    def schedule_update(self, target, due):
        state = self.state()
        if (state["phase"] != "idle" or self.launch() is not None or self.update_started() or not _epoch(due)
                or not isinstance(target, str) or not 0 < len(target) <= 64):
            raise JournalError("schedule requires a stopped, committed generation")
        expected = state["active"], target, due
        pending = self.schedule()
        if pending == expected:
            return
        if pending is not None:
            raise JournalError("a different generation update is already scheduled")
        self._commit("INSERT INTO schedule VALUES (1, ?, ?, ?, 0)", expected, create_schedule=not self._has_schedule)
        if self.schedule() != expected:
            self._uncertain = True
            raise JournalError("generation schedule readback mismatch")

    def discard_schedule(self, expected):
        if expected is None or self.schedule() != expected:
            raise JournalError("generation schedule changed")
        self._commit("DELETE FROM schedule WHERE singleton=1", ())

    def prepare(self, candidate, *, schedule=None):
        state = self.state()
        if state["phase"] != "idle" or not _token(candidate) or candidate == state["active"]:
            raise JournalError("invalid generation candidate transition")
        if self.schedule() != schedule or self.launch() is not None or (schedule is not None and not self.update_started()):
            raise JournalError("cannot prepare while generation launch or schedule is unresolved")
        self._write(dict(active=state["active"], previous=state["active"], candidate=candidate, phase="prepared"),
                    consume=schedule is not None)

    def select(self):
        state = self.state()
        if state["phase"] != "prepared":
            raise JournalError("selection requires a prepared generation")
        self._write(state | {"active": state["candidate"], "phase": "selected"})

    def admit(self):
        state = self.state()
        if state["phase"] != "selected":
            raise JournalError("client admission requires a selected generation")
        self._write(state | {"phase": "admitted"})

    def rollback(self):
        state = self.state()
        if state["phase"] not in ("prepared", "selected"):
            raise JournalError("rollback is forbidden once the generation may have served clients")
        self._write(dict(active=state["previous"], previous=None, candidate=None, phase="idle"))

    def finish(self):
        state = self.state()
        if state["phase"] != "admitted":
            raise JournalError("completion requires an admitted generation")
        self._write(dict(active=state["active"], previous=None, candidate=None, phase="idle"))
