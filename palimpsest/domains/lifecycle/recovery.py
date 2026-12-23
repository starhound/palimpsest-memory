"""Legacy integrity probe and fail-closed backup/restore compatibility names.

Use palimpsest.recovery_drill for identity- and evidence-checked recovery with
capture-key preservation. The old two-path API cannot express that contract.
"""
import sqlite3
from contextlib import closing
from pathlib import Path

def integrity_check(path):
    path=Path(path)
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            result=db.execute("PRAGMA integrity_check").fetchone()[0]
            return {"status":"ok" if result == "ok" else "error", "result":result, "path":str(path)}
    except (sqlite3.DatabaseError, OSError) as exc:
        return {"status":"error", "result":str(exc), "path":str(path)}


def refuse_legacy_recovery(operation):
    """Reject before touching paths; safe for public compatibility boundaries.

    Never infer a trusted identity from the source or manufacture restore
    evidence. Do not silently route restore to backup or publish a DB-only copy.
    This helper performs no I/O and includes no caller data in its error.
    """
    command = "backup" if operation == "backup" else "restore-drill"
    raise ValueError(
        "legacy DB-only backup/restore is retired; use python -m "
        f"palimpsest.recovery_drill {command} SOURCE NEW_DESTINATION "
        "--evidence MANIFEST --expected-database-id TRUSTED_ID; "
        "see docs/recovery-completion.md and docs/backup-compatibility.md; "
        "no live replacement or promotion is authorized")


def backup_database(source, destination):
    """Retained import/signature only; always raises ValueError without I/O."""
    refuse_legacy_recovery("backup")


def restore_database(backup, destination):
    """Retained import/signature only; always raises ValueError without I/O."""
    refuse_legacy_recovery("restore")
