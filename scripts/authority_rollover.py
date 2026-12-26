"""Operator-only concrete-index split rehearsal; never activates or deletes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from typing import Any


class RolloverError(RuntimeError):
    """An unsafe or unverifiable rollover precondition was found."""


def _safe_name(name: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,254}", name)) and not name.startswith(("_", "-", "+")) and not name.endswith((".", "_", "-"))


def _entry(response: dict[str, Any], name: str, field: str) -> Any:
    try:
        return response[name][field]
    except (KeyError, TypeError):
        raise RolloverError(f"missing {field} for {name}") from None


def _settings(cluster: Any, index: str) -> dict[str, Any]:
    return _entry(cluster.call("GET", f"/{index}/_settings?flat_settings=true"), index, "settings")


def _check_block(cluster: Any, index: str, uuid: str) -> dict[str, Any]:
    settings = _settings(cluster, index)
    if settings.get("index.uuid") != uuid:
        raise RolloverError("source UUID does not match pinned UUID")
    if str(settings.get("index.blocks.write", "false")).lower() != "true":
        raise RolloverError("source must remain write-blocked")
    return settings


def _comparable_settings(settings: dict[str, Any]) -> dict[str, Any]:
    ignored = {"index.uuid", "index.number_of_shards"}
    return {key: value for key, value in settings.items() if key not in ignored}


def _read_all(cluster: Any, index: str) -> tuple[str, int]:
    """Compare page streams using a private disk-backed ID/digest table."""
    db = tempfile.NamedTemporaryFile(prefix="authority-rollover-", suffix=".sqlite3", delete=False)
    db.close()
    conn = sqlite3.connect(db.name)
    scroll_id = None
    count = 0
    completed = False
    try:
        conn.execute("CREATE TABLE docs (id TEXT PRIMARY KEY, digest TEXT NOT NULL)")
        page = cluster.call("POST", f"/{index}/_search?scroll=2m&allow_partial_search_results=false",
                            {"size": 500, "sort": ["_doc"], "track_total_hits": True,
                             "query": {"match_all": {}}})
        while True:
            shards = page.get("_shards") if isinstance(page, dict) else None
            hits_container = page.get("hits") if isinstance(page, dict) else None
            if (not isinstance(shards, dict)
                    or any(type(shards.get(key)) is not int or shards[key] < 0
                           for key in ("total", "successful", "failed", "skipped"))
                    or shards["failed"] != 0 or shards["skipped"] != 0
                    or shards["successful"] != shards["total"] or shards["total"] < 1
                    or page.get("timed_out") is not False
                    or ("terminated_early" in page and page["terminated_early"] is not False)
                    or not isinstance(hits_container, dict)
                    or not isinstance(hits_container.get("hits"), list)):
                raise RolloverError("document reconciliation search incomplete")
            hits = hits_container["hits"]
            scroll_id = page.get("_scroll_id", scroll_id)
            for hit in hits:
                if (not isinstance(hit, dict) or hit.get("_index") != index
                        or not isinstance(hit.get("_source"), dict)
                        or not isinstance(hit.get("_id"), str) or not hit["_id"]):
                    raise RolloverError("missing or wrong-index document in reconciliation")
                digest = hashlib.sha256(json.dumps(hit["_source"], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
                try:
                    conn.execute("INSERT INTO docs VALUES (?, ?)", (hit["_id"], digest))
                except sqlite3.IntegrityError:
                    raise RolloverError("duplicate document ID in reconciliation") from None
                count += 1
            if not hits:
                break
            if not isinstance(scroll_id, str) or not scroll_id:
                raise RolloverError("document reconciliation missing scroll ID")
            page = cluster.call("POST", "/_search/scroll", {"scroll": "2m", "scroll_id": scroll_id})
        conn.commit()
        completed = True
        return db.name, count
    finally:
        if scroll_id:
            try:
                cleared = cluster.call("DELETE", "/_search/scroll", {"scroll_id": [scroll_id]})
                if not isinstance(cleared, dict) or cleared.get("succeeded") is not True:
                    raise RolloverError("scroll cleanup was not confirmed")
            except Exception as exc:
                conn.close()
                if os.path.exists(db.name):
                    os.unlink(db.name)
                if isinstance(exc, RolloverError):
                    raise
                raise RolloverError("scroll cleanup failed") from exc
        conn.close()
        if not completed:
            os.unlink(db.name)



def rollover_concrete_generation(cluster: Any, source: str, successor: str, *, authority_id: str, expected_uuid: str, target_shards: int, trigger_bytes: int = 10 * 1024**3, operator_authorizer: Any = None, warning_sink: Any = None) -> dict[str, Any]:
    """Split a fenced concrete index; return only a non-activating handoff receipt.

    Writers must already be stopped/drained externally. `_split` preserves the
    source mapping and settings (including vector/kNN settings); no alias change
    or deletion is performed here.
    """
    if not callable(operator_authorizer) or not operator_authorizer():
        raise RolloverError("explicit operator authorization is required")
    if warning_sink is not None and not callable(warning_sink):
        raise RolloverError("warning_sink must be callable")
    if not _safe_name(source) or not _safe_name(successor) or source == successor or not authority_id or not expected_uuid:
        raise RolloverError("unsafe concrete names or missing identity/UUID")
    if isinstance(target_shards, bool) or not isinstance(target_shards, int) or target_shards < 2:
        raise RolloverError("successor must have at least two primary shards")
    if isinstance(trigger_bytes, bool) or not isinstance(trigger_bytes, int) or trigger_bytes <= 0:
        raise RolloverError("trigger_bytes must be positive")
    source_settings = _check_block(cluster, source, expected_uuid)
    source_health = cluster.call("GET", f"/_cluster/health/{source}")
    if source_health.get("status") != "green":
        raise RolloverError("source index must be green")
    shards = int(source_settings.get("index.number_of_shards", 0))
    routing_shards = int(source_settings.get("index.number_of_routing_shards", shards))
    if (shards < 1 or target_shards <= shards or target_shards > routing_shards
            or routing_shards % target_shards or target_shards % shards):
        raise RolloverError("target shard count must be a larger supported multiple of source shards and divisor of routing shards")
    stats = cluster.call("GET", f"/{source}/_stats/store?level=shards")
    shard_status = stats.get("_shards")
    if (not isinstance(shard_status, dict)
            or any(type(shard_status.get(key)) is not int or shard_status[key] < 0
                   for key in ("total", "successful", "failed", "skipped"))
            or shard_status["failed"] != 0 or shard_status["skipped"] != 0
            or shard_status["successful"] != shard_status["total"]):
        raise RolloverError("primary-shard stats incomplete")
    replicas_raw = source_settings.get("index.number_of_replicas", "0")
    try:
        replicas = int(replicas_raw)
    except (TypeError, ValueError):
        raise RolloverError("source replica setting is malformed") from None
    if replicas < 0 or str(replicas) != str(replicas_raw):
        raise RolloverError("source replica setting is malformed")
    shard_rows = stats.get("indices", {}).get(source, {}).get("shards", {})
    if not isinstance(shard_rows, dict) or set(shard_rows) != {str(i) for i in range(shards)}:
        raise RolloverError("primary-shard stats do not cover each source shard exactly once")
    primary_sizes = []
    aggregate_copies = 0
    expected_copies_per_shard = 1 + replicas
    for shard_id in sorted(shard_rows, key=int):
        rows = shard_rows[shard_id]
        if not isinstance(rows, list) or len(rows) != expected_copies_per_shard:
            raise RolloverError("shard copy accounting does not match configured replicas")
        aggregate_copies += len(rows)
        primaries = []
        nodes = set()
        for row in rows:
            if not isinstance(row, dict):
                raise RolloverError("shard copy accounting contains malformed row")
            routing = row.get("routing")
            node = routing.get("node") if isinstance(routing, dict) else None
            if (not isinstance(routing, dict) or type(routing.get("primary")) is not bool
                    or not isinstance(node, str) or not node
                    or routing.get("state") != "STARTED"):
                raise RolloverError("shard copy accounting contains unassigned or malformed state/node")
            if node in nodes:
                raise RolloverError("shard copies must be assigned to distinct nodes")
            nodes.add(node)
            if routing["primary"]:
                primaries.append(row)
        if len(primaries) != 1:
            raise RolloverError("each source shard must have exactly one primary copy")
        size = primaries[0].get("store", {}).get("size_in_bytes")
        if type(size) is not int or size < 0:
            raise RolloverError("primary-shard stats incomplete")
        primary_sizes.append(size)
    if (shard_status["total"] != aggregate_copies
            or shard_status["successful"] != aggregate_copies):
        raise RolloverError("primary-shard stats do not account for all assigned copies")
    largest_primary_bytes = max(primary_sizes)
    if warning_sink is not None and largest_primary_bytes >= trigger_bytes * 0.8:
        warning_sink(f"{source} largest primary shard reached at least 80% of configured rollover trigger")
    if largest_primary_bytes < trigger_bytes:
        raise RolloverError("largest primary-shard bytes have not reached configured rollover trigger")
    # Check free space on each node hosting a source primary, not only cluster sum.
    node_stats = cluster.call("GET", "/_nodes/stats/fs")
    node_free = {node_id: node.get("fs", {}).get("total", {}).get("available_in_bytes", 0) for node_id, node in node_stats.get("nodes", {}).items()}
    allocations = cluster.call("GET", f"/_cat/shards/{source}?format=json&h=prirep,node")
    primary_nodes = {row.get("node") for row in allocations if row.get("prirep") == "p"}
    node_names = {node.get("name"): node_id for node_id, node in node_stats.get("nodes", {}).items()}
    if not primary_nodes or any(node_names.get(name) is None or node_free[node_names[name]] < largest_primary_bytes * 2 for name in primary_nodes):
        raise RolloverError("insufficient or unverifiable free disk on source primary nodes")
    existing = cluster.call("GET", f"/_cat/indices/{successor}?format=json")
    if existing:
        raise RolloverError("successor must not already exist")
    source_map = _entry(cluster.call("GET", f"/{source}/_mapping"), source, "mappings")
    before_db, before_count = _read_all(cluster, source)
    if before_count != cluster.call("GET", f"/{source}/_count").get("count"):
        os.unlink(before_db)
        raise RolloverError("source document count changed or is incomplete")
    # OpenSearch split derives the target mapping/settings from the source.
    cluster.call("PUT", f"/{source}/_split/{successor}?wait_for_active_shards=all", {"settings": {"index.number_of_shards": target_shards}})
    cluster.call("GET", f"/{successor}/_refresh")
    health = cluster.call("GET", f"/_cluster/health/{successor}?wait_for_status=green&wait_for_no_relocating_shards=true&timeout=5m")
    if health.get("status") != "green" or health.get("relocating_shards", 0) != 0:
        raise RolloverError("successor not green and recovered")
    target_map = _entry(cluster.call("GET", f"/{successor}/_mapping"), successor, "mappings")
    target_settings = _settings(cluster, successor)
    if target_map != source_map or int(target_settings.get("index.number_of_shards", 0)) != target_shards or _comparable_settings(target_settings) != _comparable_settings(source_settings):
        raise RolloverError("successor mapping or required index settings differ")
    after_db, after_count = _read_all(cluster, successor)
    try:
        target_count = cluster.call("GET", f"/{successor}/_count").get("count")
        if before_count != after_count or after_count != target_count:
            raise RolloverError("per-ID reconciliation count failed")
        left = sqlite3.connect(before_db)
        try:
            left.execute("ATTACH DATABASE ? AS target", (after_db,))
            mismatch = left.execute("SELECT id, digest FROM docs EXCEPT SELECT id, digest FROM target.docs LIMIT 1").fetchone()
            reverse = left.execute("SELECT id, digest FROM target.docs EXCEPT SELECT id, digest FROM docs LIMIT 1").fetchone()
            if mismatch or reverse:
                raise RolloverError("per-ID source reconciliation failed")
        finally:
            left.close()
    finally:
        os.unlink(before_db)
        os.unlink(after_db)
    source_after = _check_block(cluster, source, expected_uuid)
    if source_after.get("index.uuid") != source_settings.get("index.uuid"):
        raise RolloverError("source UUID changed during split")
    if not cluster.call("GET", f"/_cat/indices/{successor}?format=json"):
        raise RolloverError("successor disappeared during verification")
    return {"format": "palimpsest-authority-rollover-handoff-v2", "authority_id": authority_id,
            "source": source, "source_uuid": expected_uuid, "successor": successor,
            "source_count": before_count, "successor_count": after_count, "target_shards": target_shards,
            "source_write_blocked": True, "activated": False, "deletion_performed": False,
            "operator_action": "validate trusted lineage and switch client configuration externally; retain source blocked for rollback"}
