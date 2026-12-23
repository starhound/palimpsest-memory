"""Bounded, scope-admitted collection windows; no wildcard semantic search."""
import sqlite3
import time

from palimpsest.retrieval import support_decision

WINDOW = 20


def overview_rows(store, principal, position):
    scope, params = store._candidate_scope_sql(principal)
    temporal = store._temporal_eligibility_sql()
    gates = " AND ".join(expr for _, expr in store._candidate_policy_stages("m.status='active'", temporal))
    with store._connection() as db:
        now = store._now(db)
        deadline = time.monotonic() + 0.25
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 2000)
        try:
            rows = db.execute(
                f"SELECT m.* FROM memories m WHERE {scope} AND {gates} ORDER BY m.created_at,m.id LIMIT ? OFFSET ?",
                (*params, now, now, now, 0, WINDOW + 1, position - 1),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if "interrupt" in str(exc).lower():
                raise ValueError("Overview scan budget reached; no partial snapshot") from None
            raise
        finally:
            db.set_progress_handler(None, 0)
    # SQL excludes temporal/private records before pagination. Canonical support
    # decision adds provenance/conflict admission without query-shaped invention.
    out = []
    for raw in rows[:WINDOW]:
        row = dict(raw)
        eligible = support_decision(row, threshold=store.support_threshold).supported
        if eligible:
            row = store._filter_forgotten_candidates([row], principal=principal)
            out.append(row[0] if row else None)
        else:
            out.append(None)
    return out, len(rows) > WINDOW
