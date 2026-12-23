"""Read-only, bounded inspection of historical experimental source bindings.

This reports derived metadata, not deletion authority or source eligibility.
"""

from .bsc_source_binding import _present


def inspect_bindings(store, expected_database_id, *, limit=100, after=None):
    """Inspect one scoped page in a single admitted SQLite read snapshot."""
    if not store.read_only:
        raise ValueError("read-only Store required")
    if not isinstance(expected_database_id, str) or not 1 <= len(expected_database_id) <= 128:
        raise ValueError("expected database identity required")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    if after is not None and (not isinstance(after, str) or not 1 <= len(after) <= 512):
        raise ValueError("invalid binding cursor")
    with store.read_session(), store._connection() as db:
        database_id = db.execute(
            "SELECT value FROM schema_meta WHERE key='database_id'"
        ).fetchone()[0]
        if database_id != expected_database_id:
            raise ValueError("database identity mismatch")
        # Optional binding absence is meaningful only with its projection table.
        # Do not certify an empty inventory when that required relation is gone.
        db.execute("SELECT id,namespace,workspace,memory_id FROM bsc_projections LIMIT 0")
        present = _present(db)
        rows = db.execute(
            "SELECT b.projection_id, b.database_id, b.memory_id, "
            "p.id AS current_id, p.namespace AS current_namespace, "
            "p.workspace AS current_workspace, p.memory_id AS current_memory_id "
            "FROM bsc_source_bindings_v1 b LEFT JOIN bsc_projections p "
            "ON p.id=b.projection_id "
            "WHERE b.namespace=? AND b.workspace=? "
            "AND (? IS NULL OR b.projection_id > ?) "
            "ORDER BY b.projection_id LIMIT ?",
            (store.namespace, store.workspace, after, after, limit + 1),
        ).fetchall() if present else []
        has_more = len(rows) > limit
        result = []
        counts = {"orphan": 0, "retained": 0, "ambiguous": 0}
        for row in rows[:limit]:
            if row["database_id"] != database_id:
                classification = "ambiguous"
            elif row["current_id"] is None:
                classification = "orphan"
            elif (row["current_namespace"], row["current_workspace"], row["current_memory_id"]) == (
                store.namespace, store.workspace, row["memory_id"]
            ):
                classification = "retained"
            else:
                classification = "ambiguous"
            counts[classification] += 1
            result.append({"projection_id": row["projection_id"], "classification": classification})
        return {
            "version": "bsc-binding-inspection-v1",
            "database_id": database_id,
            "namespace": store.namespace,
            "workspace": store.workspace,
            "binding_table": "present" if present else "absent",
            "read_only": True,
            "deletion_authorized": False,
            "rows": result,
            "counts": counts,
            "count_scope": "returned_page",
            "has_more": has_more,
            "next_after": result[-1]["projection_id"] if has_more else None,
            "exhaustive": after is None and not has_more,
        }
