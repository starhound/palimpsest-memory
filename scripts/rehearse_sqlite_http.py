"""Linux-only cooperative launcher for disposable published-wheel HTTP rehearsals.

Run with the tested virtual environment's Python, in a private fixture directory.
This is not a lock against direct or unmanaged access to SQLite.
"""

import fcntl
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def main():
    database, port, expected = sys.argv[1:]
    root = Path.cwd()
    path = root / "authority.sqlite3"
    if Path(database) != path or root.stat().st_mode & 0o077 or not expected:
        raise SystemExit("expected an isolated fixture directory and database")
    # All cooperating launchers use this same directory inode. The descriptor
    # survives exec, so the server, not its test parent, owns the lease until exit.
    lease = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("writer busy", file=sys.stderr)
        return 75
    if expected == "--new":
        if os.path.lexists(path):
            raise SystemExit("initial database already exists")
    else:
        if path.is_symlink() or not path.is_file():
            raise SystemExit("missing or indirect fixture database")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT value FROM schema_meta WHERE key='database_id'"
            ).fetchall()
        if rows != [(expected,)]:
            print("database identity mismatch", file=sys.stderr)
            return 65
    os.set_inheritable(lease, True)
    python = sys.executable
    os.execv(
        python,
        [
            python,
            "-IB",
            str(Path(python).with_name("palimpsest-global")),
            "--db",
            str(path),
            "--host",
            "127.0.0.1",
            "--port",
            port,
            "--shutdown-timeout",
            "3",
        ],
    )


if __name__ == "__main__":
    raise SystemExit(main())
