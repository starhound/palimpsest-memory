"""Capture and compare bounded, metadata-only code index revisions."""
import hashlib
import json
import os
import uuid

MAX_SNAPSHOTS_PER_REPOSITORY = 10
MAX_SNAPSHOT_RECORDS = 100_000
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_FIELD_BYTES = 2048
MAX_COMPARE_OUTPUT_BYTES = 128 * 1024
MAX_COMPARE_WORK = MAX_SNAPSHOT_RECORDS * 2


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def _key(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _fit(record):
    return all(value is None or len(str(value).encode()) <= MAX_FIELD_BYTES
               for value in record.values())


def _table_exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='index_history_snapshots'").fetchone() is not None


def _coverage_receipt(value):
    if not isinstance(value, dict):
        return {"status": "unknown", "reason": "coverage_not_recorded"}
    receipt = {
        "scope": "eligible_tracked_paths_plus_explicit_selection",
        "status": value.get("status"),
        "reason": value.get("reason"),
        "policy_fingerprint": value.get("policy_fingerprint"),
        "tracked_path_count": value.get("tracked_path_count"),
        "indexed_path_count": value.get("indexed_path_count"),
        "excluded_path_count": value.get("excluded_path_count"),
        "unavailable_path_count": value.get("unavailable_path_count"),
        "explicitly_selected_untracked_count": value.get("explicitly_selected_untracked_count"),
    }
    count_keys = ("tracked_path_count", "indexed_path_count", "excluded_path_count",
                  "unavailable_path_count", "explicitly_selected_untracked_count")
    if (
        receipt["status"] not in {"complete", "partial"}
        or receipt["reason"] not in {
            None, "policy_coverage_incomplete", "unresolved_module_imports",
            "parser_outcomes_incomplete", "source_graph_incomplete", "edge_limit",
            "node_limit", "component_output_limit",
        }
        or not isinstance(receipt["policy_fingerprint"], str)
        or len(receipt["policy_fingerprint"]) != 64
        or any(char not in "0123456789abcdef" for char in receipt["policy_fingerprint"])
        or any(type(receipt[key]) is not int or receipt[key] < 0 or receipt[key] > MAX_SNAPSHOT_RECORDS
               for key in count_keys)
    ):
        return {"status": "unknown", "reason": "coverage_not_recorded"}
    if len(_canonical(receipt)) > MAX_FIELD_BYTES:
        return {"status": "unknown", "reason": "coverage_metadata_limit"}
    return receipt


def _decode_coverage(value):
    if not isinstance(value, str) or len(value.encode("utf-8")) > MAX_FIELD_BYTES:
        return {"status": "unknown", "reason": "coverage_metadata_unavailable"}
    try:
        receipt = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return {"status": "unknown", "reason": "coverage_metadata_unavailable"}
    normalized = _coverage_receipt(receipt)
    if normalized != receipt:
        return {"status": "unknown", "reason": "coverage_metadata_unavailable"}
    return normalized


def capture_snapshot(index, db, repository_id, repository, revision, branch, principal=None, budget=None, coverage=None):
    """Append a complete manifest after index CAS checks, within its transaction."""
    if not _table_exists(db):
        return None
    from .repository_history_migration import EDGES, FILES, SNAPSHOTS, SYMBOLS
    scope = (index.store.namespace, index.store.workspace)
    owner = (getattr(principal, "agent", None), getattr(principal, "deployment", None))
    coverage_json = _canonical(_coverage_receipt(coverage)).decode("ascii")
    counts = {
        "files": db.execute("SELECT count(*) FROM code_files WHERE repository_id=?", (repository_id,)).fetchone()[0],
        "symbols": db.execute("SELECT count(*) FROM code_symbols WHERE repository_id=?", (repository_id,)).fetchone()[0],
        "edges": db.execute("SELECT count(*) FROM code_edges WHERE repository_id=?", (repository_id,)).fetchone()[0],
    }
    record_count = sum(counts.values())
    state = "complete"
    digest = hashlib.sha256()
    manifest_bytes = 0
    files, symbols, edges = [], [], []
    processed = 0
    def check_budget():
        nonlocal processed
        processed += 1
        if budget is not None and processed % 128 == 0:
            budget.check("sql_or_validation")

    if record_count > MAX_SNAPSHOT_RECORDS:
        state = "unavailable_limit"
    else:
        if budget is not None:
            budget.check("sql_or_validation")
        file_rows = db.execute("SELECT path,hash,language,size FROM code_files WHERE repository_id=? ORDER BY path", (repository_id,))
        for row in file_rows:
            check_budget()
            record = {"path": row["path"], "content_sha256": row["hash"], "language": row["language"], "size": row["size"]}
            encoded = _canonical({"file": record})
            manifest_bytes += len(encoded)
            if manifest_bytes > MAX_SNAPSHOT_BYTES or not _fit(record):
                state = "unavailable_limit"
                break
            files.append(record)
        if state == "complete":
            symbol_rows = db.execute("""SELECT f.path,s.name,s.qualified_name,s.kind,s.line,s.end_line,s.signature
                FROM code_symbols s JOIN code_files f ON f.id=s.file_id
                WHERE s.repository_id=? ORDER BY f.path,s.qualified_name,s.kind,s.line,s.end_line""", (repository_id,))
            occurrences = {}
            for row in symbol_rows:
                check_budget()
                base = (row["path"], row["qualified_name"], row["kind"])
                ordinal = occurrences.get(base, 0)
                occurrences[base] = ordinal + 1
                signature_hash = hashlib.sha256(row["signature"].encode()).hexdigest() if row["signature"] else None
                record = {"symbol_key": _key([*base, ordinal]), "path": row["path"], "name": row["name"],
                          "qualified_name": row["qualified_name"], "kind": row["kind"],
                          "line_start": row["line"], "line_end": row["end_line"],
                          "signature_sha256": signature_hash}
                encoded = _canonical({"symbol": record})
                manifest_bytes += len(encoded)
                if manifest_bytes > MAX_SNAPSHOT_BYTES or not _fit(record):
                    state = "unavailable_limit"
                    break
                symbols.append(record)
        if state == "complete":
            edge_rows = db.execute("""SELECT sf.path AS source_path,ss.name AS source_name,ss.kind AS source_kind,
                ss.qualified_name AS source_qualified,e.kind AS relation,e.target_name,e.resolution,e.line,
                tf.path AS target_path,ts.qualified_name AS target_qualified,ts.kind AS target_kind
                FROM code_edges e JOIN code_files sf ON sf.id=e.file_id
                LEFT JOIN code_symbols ss ON ss.id=e.source_symbol_id
                LEFT JOIN code_symbols ts ON ts.id=e.resolved_symbol_id
                LEFT JOIN code_files tf ON tf.id=ts.file_id
                WHERE e.repository_id=? ORDER BY sf.path,ss.qualified_name,ss.kind,e.kind,e.target_name,tf.path,ts.qualified_name,ts.kind,e.line""", (repository_id,))
            occurrences = {}
            for row in edge_rows:
                check_budget()
                base = (row["source_path"], row["source_qualified"], row["source_kind"], row["relation"],
                        row["target_name"], row["target_path"], row["target_qualified"], row["target_kind"])
                ordinal = occurrences.get(base, 0)
                occurrences[base] = ordinal + 1
                record = {"edge_key": _key([*base, ordinal]), "source_path": row["source_path"],
                          "source_name": row["source_name"], "source_kind": row["source_kind"],
                          "relation": row["relation"], "target_name": row["target_name"],
                          "target_path": row["target_path"], "target_qualified_name": row["target_qualified"],
                          "target_kind": row["target_kind"], "resolution": row["resolution"], "line": row["line"]}
                encoded = _canonical({"edge": record})
                manifest_bytes += len(encoded)
                if manifest_bytes > MAX_SNAPSHOT_BYTES or not _fit(record):
                    state = "unavailable_limit"
                    break
                edges.append(record)
    if state == "unavailable_limit":
        files, symbols, edges = [], [], []
        manifest_sha256 = None
    else:
        for records, label in ((files, "file"), (symbols, "symbol"), (edges, "edge")):
            for encoded in sorted(_canonical({label: record}) for record in records):
                digest.update(encoded + b"\n")
        manifest_sha256 = digest.hexdigest()
    identity = hashlib.sha256(os.fsencode(repository)).hexdigest()
    if state == "complete":
        existing = db.execute(f"""SELECT snapshot_id,created_at FROM {SNAPSHOTS}
            WHERE repository_id=? AND repository_identity=? AND namespace=? AND workspace=?
            AND owner_agent IS ? AND owner_deployment IS ? AND revision=? AND manifest_sha256=?
            AND branch=? AND manifest_state='complete' AND coverage_json=?
            ORDER BY created_at DESC LIMIT 1""",
            (repository_id, identity, *scope, *owner, revision, manifest_sha256, branch, coverage_json)).fetchone()
        if existing:
            return {"snapshot_id": existing["snapshot_id"], "repository_identity": identity,
                    "revision": revision, "manifest_state": "complete", "content_state": "metadata_only",
                    "manifest_sha256": manifest_sha256, **counts, "created_at": existing["created_at"],
                    "snapshot_reused": True, "index_coverage": json.loads(coverage_json)}
    snapshot_id = str(uuid.uuid4())
    if budget is not None:
        budget.check("sql_or_validation")
    db.execute(f"""INSERT INTO {SNAPSHOTS}(snapshot_id,repository_id,repository_identity,namespace,workspace,
        owner_agent,owner_deployment,revision,branch,manifest_state,manifest_sha256,file_count,symbol_count,
        edge_count,record_count,manifest_bytes,content_state,coverage_json)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (snapshot_id, repository_id, identity, *scope, *owner, revision, branch, state, manifest_sha256,
         counts["files"], counts["symbols"], counts["edges"], record_count, manifest_bytes,
         "metadata_only", coverage_json))
    if state == "complete":
        db.executemany(f"INSERT INTO {FILES}(snapshot_id,path,content_sha256,language,size) VALUES(?,?,?,?,?)",
                        [(snapshot_id, r["path"], r["content_sha256"], r["language"], r["size"]) for r in files])
        db.executemany(f"INSERT INTO {SYMBOLS}(snapshot_id,symbol_key,path,name,qualified_name,kind,line_start,line_end,signature_sha256) VALUES(?,?,?,?,?,?,?,?,?)",
                        [(snapshot_id, r["symbol_key"], r["path"], r["name"], r["qualified_name"], r["kind"], r["line_start"], r["line_end"], r["signature_sha256"]) for r in symbols])
        db.executemany(f"INSERT INTO {EDGES}(snapshot_id,edge_key,source_path,source_name,source_kind,relation,target_name,target_path,target_qualified_name,target_kind,resolution,line) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        [(snapshot_id, r["edge_key"], r["source_path"], r["source_name"], r["source_kind"], r["relation"], r["target_name"], r["target_path"], r["target_qualified_name"], r["target_kind"], r["resolution"], r["line"]) for r in edges])
    if budget is not None:
        budget.check("sql_or_validation")
    old = db.execute(f"""SELECT snapshot_id FROM {SNAPSHOTS}
        WHERE repository_id=? AND repository_identity=? AND namespace=? AND workspace=?
          AND owner_agent IS ? AND owner_deployment IS ?
        ORDER BY created_at DESC,snapshot_id DESC LIMIT -1 OFFSET ?""",
                     (repository_id, identity, *scope, *owner, MAX_SNAPSHOTS_PER_REPOSITORY)).fetchall()
    for row in old:
        ident = row["snapshot_id"]
        for table in (FILES, SYMBOLS, EDGES):
            db.execute(f"DELETE FROM {table} WHERE snapshot_id=?", (ident,))
        db.execute(f"DELETE FROM {SNAPSHOTS} WHERE snapshot_id=?", (ident,))
    return {"snapshot_id": snapshot_id, "repository_identity": identity, "revision": revision,
            "manifest_state": state, "content_state": "metadata_only", "manifest_sha256": manifest_sha256,
            **counts, "created_at": db.execute(f"SELECT created_at FROM {SNAPSHOTS} WHERE snapshot_id=?", (snapshot_id,)).fetchone()[0],
            "snapshot_reused": False, "index_coverage": json.loads(coverage_json)}



def snapshot_manifest(snapshot_id, principal, db, store):
    """Internal metadata-only manifest read; requires the exact active scope."""
    from .repository_history_migration import EDGES, FILES, SNAPSHOTS, SYMBOLS
    if not isinstance(snapshot_id, str) or len(snapshot_id) > 80:
        return None
    row = db.execute(f"""SELECT s.* FROM {SNAPSHOTS} s
        JOIN code_repository_scopes scope ON scope.repository_id=s.repository_id
        WHERE s.snapshot_id=? AND s.namespace=? AND s.workspace=?
          AND scope.namespace=? AND scope.workspace=?
          AND s.owner_agent IS ? AND s.owner_deployment IS ?""",
        (snapshot_id, store.namespace, store.workspace, store.namespace, store.workspace,
         getattr(principal, "agent", None), getattr(principal, "deployment", None))).fetchone()
    if (row is None or row["manifest_state"] != "complete"
            or type(row["record_count"]) is not int
            or row["record_count"] < 0 or row["record_count"] > MAX_SNAPSHOT_RECORDS
            or type(row["manifest_bytes"]) is not int
            or row["manifest_bytes"] < 0 or row["manifest_bytes"] > MAX_SNAPSHOT_BYTES
            or _decode_coverage(row["coverage_json"])["status"] == "unknown"):
        return None
    text_columns = {
        FILES: ("path", "content_sha256", "language"),
        SYMBOLS: ("symbol_key", "path", "name", "qualified_name", "kind", "signature_sha256"),
        EDGES: ("edge_key", "source_path", "source_name", "source_kind", "relation",
                "target_name", "target_path", "target_qualified_name", "target_kind", "resolution"),
    }
    observed_records = observed_bytes = 0
    for table, columns in text_columns.items():
        lengths = " + ".join(f"length(CAST(COALESCE({column},'') AS BLOB))" for column in columns)
        totals = db.execute(
            f"SELECT count(*),coalesce(sum({lengths}),0) FROM {table} WHERE snapshot_id=?",
            (snapshot_id,),
        ).fetchone()
        observed_records += totals[0]
        observed_bytes += totals[1]
    if (observed_records != row["record_count"] or observed_records > MAX_SNAPSHOT_RECORDS
            or observed_bytes > row["manifest_bytes"] or observed_bytes > MAX_SNAPSHOT_BYTES):
        return None
    files = [dict(r) for r in db.execute(f"SELECT path,content_sha256,language,size FROM {FILES} WHERE snapshot_id=?", (snapshot_id,))]
    symbols = [dict(r) for r in db.execute(f"SELECT symbol_key,path,name,qualified_name,kind,line_start,line_end,signature_sha256 FROM {SYMBOLS} WHERE snapshot_id=?", (snapshot_id,))]
    edges = [dict(r) for r in db.execute(f"SELECT edge_key,source_path,source_name,source_kind,relation,target_name,target_path,target_qualified_name,target_kind,resolution,line FROM {EDGES} WHERE snapshot_id=?", (snapshot_id,))]
    try:
        digest = hashlib.sha256()
        for records, label in ((files, "file"), (symbols, "symbol"), (edges, "edge")):
            for encoded in sorted(_canonical({label: record}) for record in records):
                digest.update(encoded + b"\n")
        if digest.hexdigest() != row["manifest_sha256"]:
            return None
        files.sort(key=lambda r: r["path"])
        symbols.sort(key=lambda r: (r["path"], r["qualified_name"], r["kind"], r["line_start"], r["symbol_key"]))
        edges.sort(key=lambda r: (r["source_path"], r["relation"], r["target_name"], r["edge_key"]))
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return None
    return {"snapshot": dict(row), "files": files, "symbols": symbols, "edges": edges}


def list_snapshots(db, store, path, principal, limit=10):
    from .repository_history_migration import SNAPSHOTS
    limit = max(1, min(int(limit), MAX_SNAPSHOTS_PER_REPOSITORY))
    if not _table_exists(db):
        return {"snapshots": [], "retention_limit": MAX_SNAPSHOTS_PER_REPOSITORY,
                "historical_content_available": False,
                "history_note": "No revision history has been recorded; historical source bytes are unavailable."}
    root = os.path.realpath(path)
    identity = hashlib.sha256(os.fsencode(root)).hexdigest()
    rows = db.execute(f"""SELECT s.snapshot_id,s.repository_identity,s.revision,s.branch,s.manifest_state,
        s.manifest_sha256,s.file_count,s.symbol_count,s.edge_count,s.record_count,s.manifest_bytes,
        s.content_state,s.created_at,s.coverage_json,s.owner_agent,s.owner_deployment
        FROM {SNAPSHOTS} s JOIN code_repositories r ON r.id=s.repository_id
        JOIN code_repository_scopes scope ON scope.repository_id=r.id
        WHERE r.path=? AND s.repository_identity=? AND s.namespace=? AND s.workspace=?
          AND scope.namespace=? AND scope.workspace=? AND s.owner_agent IS ? AND s.owner_deployment IS ?
        ORDER BY s.created_at DESC,s.snapshot_id DESC LIMIT ?""",
        (root, identity, store.namespace, store.workspace, store.namespace, store.workspace,
         getattr(principal, "agent", None), getattr(principal, "deployment", None), limit)).fetchall()
    snapshots = []
    for row in rows:
        item = {k: row[k] for k in row.keys()
                if k not in {"owner_agent", "owner_deployment", "coverage_json"}}
        item["index_coverage"] = _decode_coverage(row["coverage_json"])
        item["historical_content_available"] = False
        snapshots.append(item)
    return {"snapshots": snapshots,
            "retention_limit": MAX_SNAPSHOTS_PER_REPOSITORY,
            "historical_content_available": False,
            "history_note": "Snapshots retain index metadata and hashes only; historical source bytes are unavailable."}


def _diff(before, after, key, fields):
    old = {r[key]: r for r in before}
    new = {r[key]: r for r in after}
    added, removed, changed = [], [], []
    for ident in sorted(old.keys() | new.keys()):
        if ident not in old:
            added.append(dict(new[ident]))
        elif ident not in new:
            removed.append(dict(old[ident]))
        else:
            differences = {field: {"from": old[ident].get(field), "to": new[ident].get(field)}
                           for field in fields if old[ident].get(field) != new[ident].get(field)}
            if differences:
                changed.append({"from": dict(old[ident]), "to": dict(new[ident]), "fields": differences})
    return {"added": added, "removed": removed, "changed": changed}


def _diff_files(before, after):
    result = _diff(before, after, "path", ("content_sha256", "language", "size"))
    old_hashes, new_hashes = {}, {}
    for row in result["removed"]:
        old_hashes.setdefault(row["content_sha256"], []).append(row)
    for row in result["added"]:
        new_hashes.setdefault(row["content_sha256"], []).append(row)
    renamed, moved_old, moved_new = [], set(), set()
    for digest in sorted(old_hashes.keys() & new_hashes.keys()):
        if len(old_hashes[digest]) == len(new_hashes[digest]) == 1:
            old, new = old_hashes[digest][0], new_hashes[digest][0]
            renamed.append({"from": old, "to": new, "basis": "same indexed content hash"})
            moved_old.add(old["path"])
            moved_new.add(new["path"])
    result["removed"] = [row for row in result["removed"] if row["path"] not in moved_old]
    result["added"] = [row for row in result["added"] if row["path"] not in moved_new]
    result["renamed"] = renamed
    return result


def compare_snapshots(db, store, path, principal, from_id, to_id, limit=100):
    limit = max(1, min(int(limit), 100))
    if not _table_exists(db):
        raise ValueError("no revision history has been recorded")
    root = os.path.realpath(path)
    repo = db.execute("SELECT id FROM code_repositories WHERE path=?", (root,)).fetchone()
    if repo is None:
        raise ValueError("repository is not available in the current workspace")
    scope = db.execute("SELECT 1 FROM code_repository_scopes WHERE repository_id=? AND namespace=? AND workspace=?", (repo["id"], store.namespace, store.workspace)).fetchone()
    if scope is None:
        raise PermissionError("repository is not available in the current workspace")
    before = snapshot_manifest(from_id, principal, db, store)
    after = snapshot_manifest(to_id, principal, db, store)
    if before is None or after is None:
        raise ValueError("snapshot is unavailable, expired, or outside the current owner scope")
    a, b = before["snapshot"], after["snapshot"]
    identity = hashlib.sha256(os.fsencode(root)).hexdigest()
    if (a["repository_id"] != repo["id"] or b["repository_id"] != repo["id"]
            or a["repository_identity"] != identity or b["repository_identity"] != identity
            or a["namespace"] != store.namespace or b["namespace"] != store.namespace
            or a["workspace"] != store.workspace or b["workspace"] != store.workspace):
        raise PermissionError("snapshots do not belong to this repository and scope")
    if a["manifest_state"] != "complete" or b["manifest_state"] != "complete":
        raise ValueError("snapshot manifest is unavailable")
    if a["record_count"] + b["record_count"] > MAX_COMPARE_WORK:
        raise ValueError("snapshot comparison exceeds bounded work")
    output = {
        "from_snapshot": {k: a[k] for k in ("snapshot_id", "revision", "branch", "created_at", "manifest_sha256")},
        "to_snapshot": {k: b[k] for k in ("snapshot_id", "revision", "branch", "created_at", "manifest_sha256")},
        "from_index_coverage": _decode_coverage(a["coverage_json"]),
        "to_index_coverage": _decode_coverage(b["coverage_json"]),
        "historical_content_available": False,
        "history_note": "This comparison uses retained index metadata and hashes only. Historical source bytes and snippets are not stored or reconstructed.",
        "changes": {
            "files": _diff_files(before["files"], after["files"]),
            "symbols": _diff(before["symbols"], after["symbols"], "symbol_key", ("path", "name", "qualified_name", "kind", "line_start", "line_end", "signature_sha256")),
            "edges": _diff(before["edges"], after["edges"], "edge_key", (
                "source_path", "source_name", "source_kind", "relation", "target_name",
                "target_path", "target_qualified_name", "target_kind", "resolution", "line",
            )),
        },
        "truncated": False,
    }
    encoded = _canonical(output)
    if len(encoded) > MAX_COMPARE_OUTPUT_BYTES:
        # Bound each category deterministically, preserving summary counts.
        summaries = {}
        for category, entries in output["changes"].items():
            summaries[category] = {kind: len(values) for kind, values in entries.items()}
            for kind in entries:
                entries[kind] = entries[kind][:limit]
        output["truncated"] = True
        output["total_changes"] = summaries
        while len(_canonical(output)) > MAX_COMPARE_OUTPUT_BYTES and limit > 0:
            limit //= 2
            for entries in output["changes"].values():
                for kind in entries:
                    entries[kind] = entries[kind][:limit]
        if len(_canonical(output)) > MAX_COMPARE_OUTPUT_BYTES:
            raise ValueError("bounded comparison metadata exceeds response limit")
    return output
