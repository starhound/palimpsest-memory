"""Small internal SQLite unit-of-work utilities; no ownership or policy bypass."""

import sqlite3


def execute_schema_script(db, script):
    """Execute trusted schema statements without executescript's implicit COMMIT.

    A Store unit of work owns commit/rollback. Preserve that boundary even when
    schema contains quoted semicolons, comments or multi-statement triggers.
    This is not an untrusted SQL execution interface.
    """
    pending = ""
    for character in script:
        pending += character
        if character == ";" and sqlite3.complete_statement(pending):
            db.execute(pending)
            pending = ""
    if pending.strip():
        db.execute(pending)
