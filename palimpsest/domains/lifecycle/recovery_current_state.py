"""Bounded, content-free comparison of a canonical backup and current memory state.

Local filesystem operator boundary, not remote tenant authentication. Matching
snapshots do not authorize restore/promotion or prove complete deletion history.
"""

import hashlib
import json
import sqlite3
from contextlib import ExitStack
from pathlib import Path

from palimpsest import recovery_drill as recovery
from palimpsest.store import Store

VERSION = "recovery-current-state-v2"
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024


def _rows(db, table, namespace, workspace, max_rows, check):
    columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]
    if not {"namespace", "workspace"}.issubset(columns):
        raise ValueError("required scoped history unavailable")
    size = "+".join(f'coalesce(length(CAST({recovery._identifier(c)} AS BLOB)),0)' for c in columns)
    count, total = db.execute(
        f'SELECT count(*),coalesce(sum(n),0) FROM (SELECT {size} AS n FROM "{table}" '
        'WHERE namespace=? AND workspace=? LIMIT ?)',
        (namespace, workspace, max_rows + 1),
    ).fetchone()
    if count > max_rows or total > MAX_PAYLOAD_BYTES:
        raise ValueError("comparison bound exceeded")
    result = {}
    key = "id" if table == "memories" else "event_id"
    for row in db.execute(f'SELECT * FROM "{table}" WHERE namespace=? AND workspace=? ORDER BY "{key}"',
                          (namespace, workspace)):
        check()
        values = [["blob", hashlib.sha256(v).hexdigest()] if isinstance(v, bytes)
                  else [type(v).__name__, v] for v in row]
        result[row[key]] = (hashlib.sha256(recovery.canonical(values)).hexdigest(),
                            row["status"] if table == "memories" else None)
    return result


def _bsc_state(db, namespace, workspace, max_rows, check):
    """Internal typed commitments; never return derived content or digests."""
    from palimpsest import bsc_association_projection, bsc_projection, bsc_sequence_projection
    from palimpsest.domains.bsc.bsc_source_binding import _present

    scoped = "namespace=? AND workspace=?"
    native_scope = ("EXISTS (SELECT 1 FROM memories m WHERE m.id=fact_id "
                    "AND m.namespace=? AND m.workspace=?)")
    receipt_scope = ("EXISTS (SELECT 1 FROM audit_events a WHERE a.request_id=requests.request_id "
                     "AND a.namespace=? AND a.workspace=? AND a.operation GLOB 'bsc_*')")
    result = {}
    specs = [("bsc_projections", True, scoped),
             ("bsc_source_bindings_v1", _present(db), scoped),
             ("native_bsc_projection", bsc_projection._present(db), native_scope),
             ("native_bsa_projection", bsc_association_projection._present(db), native_scope),
             ("native_bsq_projection", bsc_sequence_projection._present(db), native_scope),
             ("requests", True, receipt_scope),
             ("audit_events", True, scoped + " AND operation GLOB 'bsc_*'")]
    for table, present, where in specs:
        if not present:
            result[table] = None
            continue
        if table.startswith("native_") and db.execute(
            f'SELECT 1 FROM "{table}" p WHERE NOT EXISTS '
            '(SELECT 1 FROM memories m WHERE m.id=p.fact_id) LIMIT 1'
        ).fetchone() is not None:
            raise ValueError("native projection scope unavailable")
        columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]
        size = "+".join(f'coalesce(length(CAST({recovery._identifier(c)} AS BLOB)),0)' for c in columns)
        count, total = db.execute(
            f'SELECT count(*),coalesce(sum(n),0) FROM (SELECT {size} AS n FROM "{table}" '
            f'WHERE {where} LIMIT ?)',
            (namespace, workspace, max_rows + 1),
        ).fetchone()
        if count > max_rows or total > MAX_PAYLOAD_BYTES:
            raise ValueError("comparison bound exceeded")
        digest = hashlib.sha256()
        order = ",".join(str(i + 1) for i in range(len(columns)))
        for row in db.execute(f'SELECT * FROM "{table}" WHERE {where} ORDER BY {order}',
                              (namespace, workspace)):
            check()
            values = [["blob", hashlib.sha256(v).hexdigest()] if isinstance(v, bytes)
                      else [type(v).__name__, v] for v in row]
            digest.update(recovery.canonical(values) + b"\n")
        result[table] = (count, digest.hexdigest())
    return result


def compare_current_state(backup, evidence, current, *, expected_database_id,
                          namespace, workspace, max_rows=10000, timeout=30):
    """Compare two individually pinned admitted snapshots, never promote data.

    The trusted identity and scope must come from the local operator's inventory.
    Backup hashes establish artifact binding, not origin authenticity. Scope is
    local operator-selected; unscoped direct receipts and full engine history
    remain outside this comparison, which never authorizes promotion.
    """
    if not isinstance(expected_database_id, str) or not 1 <= len(expected_database_id) <= 128:
        raise ValueError("expected identity required")
    if not all(isinstance(v, str) and v.strip() and len(v) <= 256 for v in (namespace, workspace)):
        raise ValueError("explicit scope required")
    if type(max_rows) is not int or not 1 <= max_rows <= 10000:
        raise ValueError("invalid comparison bound")
    check = recovery._deadline(timeout)
    backup, evidence, current = (Path(p).absolute() for p in (backup, evidence, current))
    recovery._distinct_paths(backup, evidence, current)
    for path in (backup, evidence, current):
        recovery._regular(path)
    if backup.samefile(current) or backup.samefile(evidence) or current.samefile(evidence):
        raise ValueError("distinct input files required")
    current_inode = (current.stat().st_dev, current.stat().st_ino)
    if any(Path(str(backup) + suffix).exists() for suffix in recovery.SIDECARS):
        raise ValueError("backup sidecars refused")
    with evidence.open("rb") as stream:
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("manifest bound exceeded")
    manifest = json.loads(raw)
    if (not isinstance(manifest, dict) or manifest.get("version") != recovery.VERSION
            or manifest.get("operation") != "backup" or manifest.get("status") != "verified"
            or manifest.get("database_id") != expected_database_id):
        raise ValueError("backup evidence identity/version mismatch")
    digest = recovery._digest(backup)
    if digest != manifest.get("sha256"):
        raise ValueError("backup differs from evidence")
    stores = [Store(path, namespace=namespace, workspace=workspace, read_only=True, initialize=False)
              for path in (backup, current)]
    with ExitStack() as stack:
        snapshots = []
        for store in stores:
            stack.enter_context(store.read_session())
            db = stack.enter_context(store.read_connection())
            identity = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
            if identity != expected_database_id:
                raise ValueError("database identity mismatch")
            db.set_progress_handler(lambda: int(recovery._expired(check)), 1000)
            snapshots.append((db, _rows(db, "memories", namespace, workspace, max_rows, check),
                              _rows(db, "forget_events", namespace, workspace, max_rows, check),
                              _bsc_state(db, namespace, workspace, max_rows, check)))
        old, now = snapshots[0][1], snapshots[1][1]
        old_history, history = snapshots[0][2], snapshots[1][2]
        if not old:
            raise ValueError("backup scope has no retained memory evidence")
        if any(history.get(key) != value for key, value in old_history.items()):
            raise ValueError("forget history regressed or changed")
        deleted = {"deleted", "tombstoned"}
        counts = {
            "backup_rows": len(old), "current_rows": len(now),
            "missing": len(old.keys() - now.keys()),
            "added": len(now.keys() - old.keys()),
            "changed": sum(old[key] != now[key] for key in old.keys() & now.keys()),
            "newly_deleted": sum(value[1] not in deleted and now.get(key, (None, None))[1] in deleted
                                 for key, value in old.items()),
            "new_forget_events": len(history.keys() - old_history.keys()),
        }
        blocked = any(counts[key] for key in ("missing", "added", "changed", "new_forget_events"))
        changed_tables = sorted(key for key in snapshots[0][3]
                                if snapshots[0][3][key] != snapshots[1][3][key])
        blocked = blocked or bool(changed_tables)
        check()
    # No lock spans the two databases or survives the call. Refuse substituted
    # inputs; a later source commit is deliberately outside this observation.
    with evidence.open("rb") as stream:
        final_evidence = stream.read(MAX_MANIFEST_BYTES + 1)
    if (recovery._digest(backup) != digest or final_evidence != raw
            or (current.stat().st_dev, current.stat().st_ino) != current_inode):
        raise ValueError("input changed during comparison")
    check()
    return {"version": VERSION, "status": "blocked" if blocked else "unchanged",
            "read_only": True, "promotion_authorized": False,
            "coverage": "scoped-memory-forget-and-bsc-state",
            "full_engine_state_compared": False,
            "complete_deletion_history_proven": False,
            "snapshot_semantics": "individually-pinned-not-distributed-lock",
            "counts": counts, "bsc_state": {"changed_tables": changed_tables,
                                           "receipt_scope": "audit-linked-bsc-only",
                                           "unscoped_receipts_compared": False,
                                           "native_scope": "current-memory-owner-or-refuse-orphans",
                                           "optional_schema_presence": "database-wide"}}


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("backup", "evidence", "current", "expected-database-id", "namespace", "workspace"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--max-rows", type=int, default=10000)
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args(argv)
    try:
        report = compare_current_state(args.backup, args.evidence, args.current,
                                       expected_database_id=args.expected_database_id,
                                       namespace=args.namespace, workspace=args.workspace,
                                       max_rows=args.max_rows, timeout=args.timeout)
    except (ValueError, OSError, sqlite3.Error, TimeoutError):
        print(json.dumps({"version": VERSION, "status": "refused",
                          "promotion_authorized": False, "error": "recovery_comparison_refused"}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 2 if report["status"] == "blocked" else 0
