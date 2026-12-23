"""Explicit SQLite-to-OpenSearch migration of a narrow current-record subset.

Only active fact roots with valid, unlinked validity intervals are representable;
correction edges, historical states, provenance, candidates, audit, retention,
and vectors are refused. A destination adapter constructs destination-specific
records and embeddings.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path


class MigrationRefused(ValueError):
    """A source, destination, or checkpoint failed the migration contract."""


_REQUIRED_META = {"schema_version": "2", "migration_id": "p2-operations-reliability-1"}
_REQUIRED_COLUMNS = {
    "id", "namespace", "workspace", "content", "source", "category", "status",
    "created_at", "parent_id", "superseded_by", "t_valid", "t_invalid", "chain_root",
    "memory_type", "preference_state",
}
_UNREPRESENTED_TABLES = (
    "correction_events", "conflict_events", "forget_events", "audit_events", "audit_chain",
    "promotion_events", "semantic_candidates", "source_turns", "source_turn_receipts",
    "stale_revalidation_events", "retention", "retention_receipts", "citations",
    "embeddings", "vector_materializations", "documents", "memory_entities", "entities",
    "episodes", "working_memory", "forget_cleanup_jobs", "forget_cleanup_pending",
    "capture_consent_events", "audit_scope", "backup_metadata",
    "immutable_evidence", "evidence_memory_links", "evidence_revision_attestations",
)
_CATEGORIES = {"general", "fact", "preference", "episodic", "procedural", "semantic"}


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def deterministic_id(database_id: str, namespace: str, workspace: str, record_id: str) -> str:
    """Stable 64-hex destination ID, domain-separated from other hash uses."""
    if not all(isinstance(v, str) and v for v in (database_id, namespace, workspace, record_id)):
        raise MigrationRefused("invalid source identity")
    material = _canonical(["palimpsest-current-record-v1", database_id, namespace, workspace, record_id])
    return hashlib.sha256(material.encode()).hexdigest()


def _source(path, namespace, workspace, *, inspect=None):
    path = Path(path)
    if not path.is_file():
        raise MigrationRefused("source database is missing")
    uri = path.resolve().as_uri() + "?mode=ro"
    db = None
    try:
        db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"schema_meta", "memories"}.issubset(tables):
            raise MigrationRefused("source schema is unsupported")
        meta_columns = list(db.execute("PRAGMA table_info(schema_meta)"))
        if (len(meta_columns) != 2 or meta_columns[0][1:6] != ("key", "TEXT", 0, None, 1)
                or meta_columns[1][1:6] != ("value", "TEXT", 1, None, 0)):
            raise MigrationRefused("source metadata layout is unsupported")
        meta = dict(db.execute("SELECT key,value FROM schema_meta"))
        if any(meta.get(k) != v for k, v in _REQUIRED_META.items()):
            raise MigrationRefused("source schema version is unsupported")
        database_id = meta.get("database_id")
        if not isinstance(database_id, str) or not database_id:
            raise MigrationRefused("source database identity is missing")
        identity = {"database_id": database_id, "schema_version": meta["schema_version"],
                    "migration_id": meta["migration_id"]}
        if inspect is not None:
            rows, digest = inspect(db, namespace, workspace, tables, meta)
            return db, identity, rows, digest
        _check_current_layout(db)
        # SQLite resolves these names case-insensitively; sqlite_master preserves case.
        legacy_tables = {name.lower() for name in tables}
        for table in _UNREPRESENTED_TABLES:
            if table in legacy_tables and db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
                raise MigrationRefused("source contains state outside current-record migration scope")
        rows = []
        query = ("SELECT id,namespace,workspace,content,source,category,status,created_at,"
                 "parent_id,superseded_by,t_valid,t_invalid,chain_root,memory_type,preference_state "
                 "FROM memories WHERE namespace=? AND workspace=? ORDER BY id")
        from palimpsest.domains.retrieval.temporal import instant_value
        for row in db.execute(query, (namespace, workspace)):
            item = dict(row)
            start = instant_value(item["t_valid"]) if item["t_valid"] is not None else None
            end = instant_value(item["t_invalid"]) if item["t_invalid"] is not None else None
            if (item["namespace"] == "" or item["workspace"] == "" or
                    not isinstance(item["id"], str) or not item["id"] or
                    not isinstance(item["content"], str) or not item["content"] or
                    not isinstance(item["source"], str) or not item["source"] or
                    item["category"] not in _CATEGORIES or item["status"] != "active" or
                    not isinstance(item["created_at"], str) or not item["created_at"] or
                    item["parent_id"] is not None or item["superseded_by"] is not None or
                    item["chain_root"] is not None or item["memory_type"] != "fact" or
                    item["preference_state"] is not None or
                    (item["t_valid"] is not None and start is None) or
                    (item["t_invalid"] is not None and (end is None or start is None or end <= start))):
                raise MigrationRefused("source contains an unrepresentable current record or interval")
            rows.append(item)
        digest = hashlib.sha256(_canonical(rows).encode()).hexdigest()
        return db, identity, rows, digest
    except MigrationRefused:
        try:
            db.close()
        except Exception:
            pass
        raise
    except (sqlite3.Error, TypeError, ValueError) as exc:
        try:
            db.close()
        except Exception:
            pass
        raise MigrationRefused("source could not be safely inspected") from exc


def _check_current_layout(db):
    info = {r[1]: r for r in db.execute("PRAGMA table_xinfo(memories)")}
    expected_not_null = {"namespace", "workspace", "content", "source", "category", "status", "created_at", "memory_type"}
    if (set(info) != _REQUIRED_COLUMNS or info["id"][5] != 1
            or any(info[name][3] != 1 for name in expected_not_null)
            or any(info[name][2].upper() != "TEXT" or info[name][6] for name in _REQUIRED_COLUMNS)):
        raise MigrationRefused("source current-record layout is unsupported")


def _write_checkpoint(path: Path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _canonical(state).encode()
    fd, temp_name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def migrate_current_records(source_path, target, *, namespace, workspace,
                            checkpoint_path, dry_run=False, batch_size=100):
    """Migrate only active, uncorrected current facts, with verified replay.

    ``target`` must provide ``verify_destination(namespace, workspace)``,
    ``get(id)``, ``create(id, source)``, and ``count()`` for the dedicated
    scope-only export index. ``get`` returns migrated fields or None; ``create``
    must be an atomic create with durable acknowledgment. Checkpoints are
    operator-owned files and advance only after every record in a batch has
    been read back exactly. Existing remote records are accepted only on exact
    source-field equality. Dry-run performs all source and destination checks
    but neither writes remotely nor creates/changes a checkpoint.
    """
    if not isinstance(namespace, str) or not namespace or not isinstance(workspace, str) or not workspace:
        raise MigrationRefused("destination scope is required")
    if type(batch_size) is not int or batch_size < 1 or batch_size > 1000:
        raise MigrationRefused("invalid migration batch size")
    db = None
    try:
        db, identity, rows, source_digest = _source(source_path, namespace, workspace)
        destination = target.verify_destination(namespace, workspace)
        if not isinstance(destination, dict) or not destination:
            raise MigrationRefused("destination identity is unverified")
        checkpoint = Path(checkpoint_path)
        binding = {"format": "palimpsest-sqlite-opensearch-current-v1", "source": identity,
                   "source_digest": source_digest, "namespace": namespace, "workspace": workspace,
                   "destination": destination, "planned_count": len(rows)}
        state = {**binding, "cursor": 0}
        if checkpoint.exists():
            try:
                saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise MigrationRefused("migration checkpoint is unreadable") from None
            if not isinstance(saved, dict) or any(saved.get(k) != v for k, v in binding.items()) or type(saved.get("cursor")) is not int or not 0 <= saved["cursor"] <= len(rows):
                raise MigrationRefused("migration checkpoint does not match source and destination")
            state = saved
        if dry_run:
            return {"status": "dry_run", "planned_count": len(rows), "verified_count": 0,
                    "source_digest": source_digest, "destination": destination,
                    "scope": {"namespace": namespace, "workspace": workspace}}
        if not checkpoint.exists():
            _write_checkpoint(checkpoint, state)
        cursor = state["cursor"]
        while cursor < len(rows):
            batch = rows[cursor:cursor + batch_size]
            for item in batch:
                ident = deterministic_id(identity["database_id"], namespace, workspace, item["id"])
                expected = {"source_record_id": item["id"], **item}
                found = target.get(ident)
                if found is None:
                    target.create(ident, expected)
                    found = target.get(ident)
                if found != expected:
                    raise MigrationRefused("destination readback mismatch")
            cursor += len(batch)
            state = {**binding, "cursor": cursor}
            _write_checkpoint(checkpoint, state)
        # Verify the full migrated set remotely, not merely the cursor count.
        for item in rows:
            ident = deterministic_id(identity["database_id"], namespace, workspace, item["id"])
            if target.get(ident) != {"source_record_id": item["id"], **item}:
                raise MigrationRefused("destination final readback mismatch")
        remote_count = target.count()
        if type(remote_count) is not int or remote_count != len(rows):
            raise MigrationRefused("destination count does not match source scope")
        return {"status": "verified", "planned_count": len(rows), "verified_count": len(rows),
                "remote_count": remote_count, "cursor": cursor, "source_digest": source_digest,
                "destination": destination, "scope": {"namespace": namespace, "workspace": workspace}}
    finally:
        if db is not None:
            db.rollback()
            db.close()


class OpenSearchExportTarget:
    """Stdlib REST adapter for a pre-created dedicated strict export index.

    It never creates or alters indexes. Only loopback HTTP is accepted; the
    index identity and exact mapping are pinned on first verification.
    """

    def __init__(self, base_url, index, *, expected_cluster_name, timeout=10):
        from urllib.parse import urlsplit
        parsed = urlsplit(base_url)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise MigrationRefused("export target must be a loopback OpenSearch origin")
        if (not isinstance(index, str) or not index or index.lower() != index
                or any(c in index for c in "\\\\/:*?\"<>| ,#")):
            raise MigrationRefused("invalid export index")
        if not isinstance(expected_cluster_name, str) or not expected_cluster_name:
            raise MigrationRefused("expected cluster identity is required")
        if type(timeout) not in (int, float) or not 0 < timeout <= 60:
            raise MigrationRefused("invalid export timeout")
        self.base_url = base_url.rstrip("/")
        self.index = index
        self.expected_cluster_name = expected_cluster_name
        self.timeout = float(timeout)
        self._identity = None

    @staticmethod
    def mapping_body(namespace, workspace):
        fields = {key: {"type": "keyword"} for key in (
            "source_record_id", "id", "namespace", "workspace", "source", "category",
            "status", "created_at", "parent_id", "superseded_by", "t_valid", "t_invalid",
            "chain_root", "memory_type", "preference_state")}
        fields["content"] = {"type": "text"}
        return {"settings": {"number_of_replicas": 0}, "mappings": {
            "dynamic": "strict", "_meta": {"migration": "palimpsest-current-v1",
                                               "namespace": namespace, "workspace": workspace},
            "properties": fields}}

    def _request(self, method, path, body=None):
        import urllib.error
        import urllib.request

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        data = None if body is None else _canonical(body).encode()
        request = urllib.request.Request(self.base_url + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        try:
            with opener.open(request, timeout=self.timeout) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise MigrationRefused("OpenSearch response exceeds limit")
                if not raw:
                    return {}
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise MigrationRefused("malformed OpenSearch response")
                return parsed
        except urllib.error.HTTPError as exc:
            exc.read(4096)
            if exc.code == 404:
                return {"_not_found": True}
            if exc.code == 409:
                return {"_conflict": True}
            raise MigrationRefused("OpenSearch request failed") from None
        except (OSError, ValueError) as exc:
            raise MigrationRefused("OpenSearch request failed") from exc

    def verify_destination(self, namespace, workspace):
        from urllib.parse import quote
        root = self._request("GET", "/")
        if (not isinstance(root, dict) or root.get("cluster_name") != self.expected_cluster_name
                or not isinstance(root.get("version"), dict)
                or root["version"].get("distribution") != "opensearch"):
            raise MigrationRefused("OpenSearch cluster identity mismatch")
        result = self._request("GET", "/" + quote(self.index, safe=""))
        if not isinstance(result, dict) or result.get("_not_found") or set(result) != {self.index}:
            raise MigrationRefused("export index is missing or ambiguous")
        details = result[self.index]
        if not isinstance(details, dict):
            raise MigrationRefused("export index metadata is malformed")
        mappings = details.get("mappings", {})
        expected = self.mapping_body(namespace, workspace)
        settings = details.get("settings", {}).get("index", {})
        if (mappings != expected["mappings"] or settings.get("number_of_replicas") not in ("0", 0)
                or not isinstance(settings.get("uuid"), str) or not settings["uuid"]):
            raise MigrationRefused("export index mapping or identity mismatch")
        observed = {"cluster_name": root["cluster_name"], "index": self.index,
                    "index_uuid": settings["uuid"], "namespace": namespace, "workspace": workspace}
        if self._identity is None:
            self._identity = observed
        elif self._identity != observed:
            raise MigrationRefused("OpenSearch destination identity changed")
        return observed

    def get(self, ident):
        from urllib.parse import quote
        result = self._request("GET", f"/{quote(self.index, safe='')}/_doc/{quote(ident, safe='')}")
        if result.get("_not_found") or result.get("found") is False:
            return None
        if (result.get("_index") != self.index or result.get("_id") != ident
                or result.get("found") is not True or not isinstance(result.get("_source"), dict)):
            raise MigrationRefused("invalid OpenSearch document readback")
        return result["_source"]

    def count(self):
        from urllib.parse import quote
        result = self._request("GET", f"/{quote(self.index, safe='')}/_count")
        if (not isinstance(result, dict) or type(result.get("count")) is not int
                or not isinstance(result.get("_shards"), dict)
                or result["_shards"].get("failed") != 0):
            raise MigrationRefused("invalid OpenSearch count response")
        return result["count"]

    def create(self, ident, source):
        from urllib.parse import quote
        result = self._request("PUT", f"/{quote(self.index, safe='')}/_create/{quote(ident, safe='')}?refresh=wait_for&wait_for_active_shards=all", source)
        if result.get("_conflict"):
            return
        if result.get("result") != "created" or result.get("_id") != ident or result.get("_index") != self.index:
            raise MigrationRefused("OpenSearch create acknowledgment mismatch")
