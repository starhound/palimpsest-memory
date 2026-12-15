"""Opt-in, scoped bitemporal local cognition timeline."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Callable, Any


def _time(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("timestamp must be ISO-8601 text")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid ISO-8601 timestamp") from exc
    if dt.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return (
        dt.astimezone(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _schema(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS cog_timeline_facts (namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL, fact_key TEXT NOT NULL, value_json TEXT NOT NULL, valid_from TEXT NOT NULL, valid_to TEXT, sys_from TEXT NOT NULL, sys_to TEXT, revision INTEGER NOT NULL, PRIMARY KEY(namespace,workspace,principal,fact_key,valid_from,sys_from))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS cog_timeline_audit (seq INTEGER PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL, fact_key TEXT NOT NULL, action TEXT NOT NULL, at TEXT NOT NULL, detail_json TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS cog_timeline_audit_no_update BEFORE UPDATE ON cog_timeline_audit BEGIN SELECT RAISE(ABORT, 'cog_timeline audit is append-only'); END"
    )
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS cog_timeline_audit_no_delete BEFORE DELETE ON cog_timeline_audit BEGIN SELECT RAISE(ABORT, 'cog_timeline audit is append-only'); END"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS cog_timeline_refs (namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL, ref_id TEXT NOT NULL, ref_revision TEXT NOT NULL, sys_from TEXT NOT NULL, sys_to TEXT, PRIMARY KEY(namespace,workspace,principal,ref_id,ref_revision,sys_from))"
    )


def dispatch(
    db: sqlite3.Connection,
    scope: tuple[str, str, str],
    op: str,
    payload: dict[str, Any],
    *,
    clock: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Dispatch put/query/retract/forget/remember operations; caller owns transaction."""
    if not isinstance(db, sqlite3.Connection):
        raise TypeError("db must be sqlite3.Connection")
    if (
        not isinstance(scope, tuple)
        or len(scope) != 3
        or any(not isinstance(x, str) or not x for x in scope)
    ):
        raise ValueError("scope must contain three trusted nonempty strings")
    if not isinstance(payload, dict) or not isinstance(op, str):
        raise ValueError("operation and JSON object payload required")
    now = _time((clock or (lambda: datetime.now(timezone.utc).isoformat()))())
    _schema(db)
    n, w, p = scope
    if op == "put":
        key = payload.get("key")
        val = payload.get("value")
        start = _time(payload.get("valid_from"))
        end = (
            _time(payload["valid_to"]) if payload.get("valid_to") is not None else None
        )
        if not isinstance(key, str) or not key or (end and end <= start):
            raise ValueError("invalid fact interval or key")
        old = db.execute(
            "SELECT MAX(revision) FROM cog_timeline_facts WHERE namespace=? AND workspace=? AND principal=? AND fact_key=?",
            scope + (key,),
        ).fetchone()[0]
        if payload.get("expected_revision") != old:
            raise ValueError("revision conflict")
        # Close current knowledge version and preserve unaffected portions around the correction.
        rows = db.execute(
            """SELECT value_json,valid_from,valid_to,revision,sys_from
               FROM cog_timeline_facts WHERE namespace=? AND workspace=? AND principal=?
               AND fact_key=? AND sys_to IS NULL AND (? IS NULL OR valid_from<?)
               AND (valid_to IS NULL OR valid_to>?)""",
            scope + (key, end, end, start),
        ).fetchall()
        for vj, a, b, rev, known in rows:
            db.execute(
                "UPDATE cog_timeline_facts SET sys_to=? WHERE namespace=? AND workspace=? AND principal=? AND fact_key=? AND valid_from=? AND sys_from=?",
                (now, n, w, p, key, a, known),
            )
            if a < start:
                db.execute(
                    "INSERT INTO cog_timeline_facts VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (n, w, p, key, vj, a, start, now, None, rev),
                )
            if end is not None and (b is None or b > end):
                db.execute(
                    "INSERT INTO cog_timeline_facts VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (n, w, p, key, vj, end, b, now, None, rev),
                )
        revision = (old or 0) + 1
        db.execute(
            "INSERT INTO cog_timeline_facts VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                n,
                w,
                p,
                key,
                json.dumps(val, sort_keys=True, separators=(",", ":")),
                start,
                end,
                now,
                None,
                revision,
            ),
        )
        db.execute(
            "INSERT INTO cog_timeline_audit(namespace,workspace,principal,fact_key,action,at,detail_json) VALUES(?,?,?,?,?,?,?)",
            (
                n,
                w,
                p,
                key,
                "put",
                now,
                json.dumps(
                    {"revision": revision, "valid_from": start, "valid_to": end},
                    sort_keys=True,
                ),
            ),
        )
        return {"ok": True, "revision": revision}
    if op == "range":
        vf = _time(payload.get("valid_from"))
        vt = _time(payload["valid_to"])
        kf = _time(payload.get("known_from", now))
        kt = _time(payload.get("known_to", now))
        if vf >= vt or kf >= kt:
            raise ValueError("range intervals must be nonempty")
        rows = db.execute(
            "SELECT fact_key,value_json,valid_from,valid_to,sys_from,sys_to,revision FROM cog_timeline_facts WHERE namespace=? AND workspace=? AND principal=? AND valid_from<? AND (valid_to IS NULL OR valid_to>?) AND sys_from<? AND (sys_to IS NULL OR sys_to>?) ORDER BY fact_key,valid_from,sys_from",
            (n, w, p, vt, vf, kt, kf),
        ).fetchall()
        return {
            "facts": [
                {
                    "key": r[0],
                    "value": json.loads(r[1]),
                    "valid_from": r[2],
                    "valid_to": r[3],
                    "known_from": r[4],
                    "known_to": r[5],
                    "revision": r[6],
                }
                for r in rows
            ]
        }
    if op == "query":
        va = _time(payload.get("valid_at"))
        ka = _time(payload.get("known_at", now))
        rows = db.execute(
            "SELECT fact_key,value_json,valid_from,valid_to,revision FROM cog_timeline_facts WHERE namespace=? AND workspace=? AND principal=? AND valid_from<=? AND (valid_to IS NULL OR ?<valid_to) AND sys_from<=? AND (sys_to IS NULL OR ?<sys_to) ORDER BY fact_key,valid_from",
            (n, w, p, va, va, ka, ka),
        ).fetchall()
        return {
            "facts": [
                {
                    "key": r[0],
                    "value": json.loads(r[1]),
                    "valid_from": r[2],
                    "valid_to": r[3],
                    "revision": r[4],
                }
                for r in rows
            ]
        }
    if op in ("retract", "forget"):
        key = payload.get("key")
        if not isinstance(key, str) or not key:
            raise ValueError("key required")
        if op == "forget":
            db.execute(
                "DELETE FROM cog_timeline_facts WHERE namespace=? AND workspace=? AND principal=? AND fact_key=?",
                scope + (key,),
            )
        else:
            db.execute(
                "UPDATE cog_timeline_facts SET sys_to=? WHERE namespace=? AND workspace=? AND principal=? AND fact_key=? AND sys_to IS NULL",
                (now, n, w, p, key),
            )
        db.execute(
            "INSERT INTO cog_timeline_audit(namespace,workspace,principal,fact_key,action,at,detail_json) VALUES(?,?,?,?,?,?,?)",
            (n, w, p, key, op, now, "{}"),
        )
        return {"ok": True}
    if op == "remember":
        records = payload.get("records", [])
        refs = payload.get("refs", [])
        if not isinstance(records, list) or not isinstance(refs, list):
            raise ValueError("records and refs must be lists")
        live = {
            (r.get("id"), r.get("revision"))
            for r in records
            if isinstance(r, dict)
            and isinstance(r.get("id"), str)
            and isinstance(r.get("revision"), str)
            and "content" in r
        }
        for ref in refs:
            if (
                not isinstance(ref, dict)
                or set(ref) != {"id", "revision"}
                or (ref["id"], ref["revision"]) not in live
            ):
                raise ValueError("stale or unauthorized reference")
        for ref in refs:
            db.execute(
                "INSERT OR IGNORE INTO cog_timeline_refs VALUES(?,?,?,?,?,?,NULL)",
                (n, w, p, ref["id"], ref["revision"], now),
            )
        return {"ok": True, "count": len(refs)}
    raise ValueError("unknown operation")
