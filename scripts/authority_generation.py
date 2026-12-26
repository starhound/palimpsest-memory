"""Fenced offline OpenSearch mutable-generation activation.

Uses the repository's Cluster.call transport and authority_rollover full-ID
scroll reconciliation. This is explicit operator tooling, never auto-cutover.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from typing import Any, Callable

from scripts.authority_rollover import RolloverError, _read_all, _safe_name


def _context(factory: Any, plan: dict[str, Any], label: str):
    if not callable(factory):
        raise RolloverError(f"explicit {label} is required")
    value = factory(plan)
    if not hasattr(value, "__enter__") or not hasattr(value, "__exit__"):
        raise RolloverError(f"{label} must be a context manager held across the whole operation")
    return value


def _settings(cluster: Any, index: str) -> dict[str, Any]:
    try:
        settings = cluster.call("GET", f"/{index}/_settings?flat_settings=true")[index]["settings"]
    except (KeyError, TypeError, AttributeError):
        raise RolloverError(f"cannot verify concrete index settings: {index}") from None
    if not isinstance(settings, dict):
        raise RolloverError(f"malformed settings for concrete index: {index}")
    return settings


def _identity(cluster: Any, index: str, expected_uuid: str, cluster_uuid: str) -> None:
    if _settings(cluster, index).get("index.uuid") != expected_uuid:
        raise RolloverError(f"concrete index UUID changed: {index}")
    root = cluster.call("GET", "/")
    if not isinstance(root, dict) or root.get("cluster_uuid") != cluster_uuid:
        raise RolloverError("OpenSearch cluster identity changed")


def _alias_target(cluster: Any, alias: str) -> str:
    response = cluster.call("GET", f"/_alias/{alias}")
    if not isinstance(response, dict) or len(response) != 1:
        raise RolloverError("alias must resolve to exactly one concrete index")
    index, detail = next(iter(response.items()))
    aliases = detail.get("aliases") if isinstance(detail, dict) else None
    config = aliases.get(alias) if isinstance(aliases, dict) else None
    if not isinstance(index, str) or not isinstance(config, dict):
        raise RolloverError("alias binding is malformed")
    if config.get("is_write_index") is not True:
        raise RolloverError("single-index alias must be explicitly its write index")
    if any(k in config for k in ("filter", "routing", "index_routing", "search_routing")):
        raise RolloverError("filtered or routed aliases are unsupported")
    return index


def _set_block(cluster: Any, index: str, blocked: bool) -> None:
    result = cluster.call("PUT", f"/{index}/_settings", {"index.blocks.write": blocked})
    if not isinstance(result, dict) or result.get("acknowledged") is not True:
        raise RolloverError("write-block transition was not acknowledged")
    observed = str(_settings(cluster, index).get("index.blocks.write", "false")).lower()
    if observed != str(blocked).lower():
        raise RolloverError("write-block readback mismatch")


def _layout_digest(cluster: Any, index: str) -> str:
    maps = cluster.call("GET", f"/{index}/_mapping")
    if not isinstance(maps, dict) or set(maps) != {index} or not isinstance(maps[index].get("mappings"), dict):
        raise RolloverError("concrete mapping response is incomplete")
    settings = _settings(cluster, index)
    ignored = {"index.uuid", "index.number_of_shards", "index.blocks.write",
               "index.provided_name", "index.creation_date", "index.creation_date_string",
               "index.version.created"}
    stable = {key: value for key, value in settings.items()
              if key not in ignored and not key.startswith("index.resize.source.")}
    canonical = json.dumps({"mapping": maps[index]["mappings"], "settings": stable},
                           sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _equal_layouts(cluster: Any, left: str, right: str) -> str:
    left_digest, right_digest = _layout_digest(cluster, left), _layout_digest(cluster, right)
    if left_digest != right_digest:
        raise RolloverError("generation mapping/settings differ")
    return left_digest


def _capture(cluster: Any, index: str) -> tuple[str, int, str]:
    path, count = _read_all(cluster, index)
    try:
        result = cluster.call("GET", f"/{index}/_count")
        shards = result.get("_shards") if isinstance(result, dict) else None
        if (not isinstance(result, dict) or type(result.get("count")) is not int
                or result["count"] < 0 or not isinstance(shards, dict)
                or any(type(shards.get(key)) is not int or shards[key] < 0
                       for key in ("total", "successful", "failed", "skipped"))
                or shards["failed"] != 0 or shards["skipped"] != 0
                or shards["successful"] != shards["total"]
                or result["count"] != count):
            raise RolloverError("full document count does not reconcile")
        db = sqlite3.connect(path)
        try:
            rows = db.execute("SELECT id, digest FROM docs ORDER BY id").fetchall()
        finally:
            db.close()
        digest = hashlib.sha256(json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        return path, count, digest
    except Exception:
        if os.path.exists(path):
            os.unlink(path)
        raise


def _equal_snapshots(cluster: Any, left: str, right: str) -> tuple[int, str]:
    for index in (left, right):
        refresh = cluster.call("POST", f"/{index}/_refresh")
        shard_info = refresh.get("_shards") if isinstance(refresh, dict) else None
        if (not isinstance(shard_info, dict)
                or any(type(shard_info.get(key)) is not int or shard_info[key] < 0
                       for key in ("total", "successful", "failed"))
                or shard_info["failed"] != 0
                or shard_info["successful"] != shard_info["total"]):
            raise RolloverError("generation refresh incomplete")
    a = b = None
    try:
        a = _capture(cluster, left)
        b = _capture(cluster, right)
        if a[1] != b[1] or a[2] != b[2]:
            raise RolloverError("generation ID/content reconciliation failed")
        return a[1], a[2]
    finally:
        for item in (a, b):
            if item is not None and os.path.exists(item[0]):
                os.unlink(item[0])


def _validate_plan(cluster: Any, plan: dict[str, Any], state: str) -> tuple[str, str]:
    if not isinstance(plan, dict) or plan.get("format") != "palimpsest-opensearch-generation-plan-v1":
        raise RolloverError("invalid generation plan")
    alias, source, successor, cluster_uuid = (plan.get("alias"), plan.get("source"),
                                              plan.get("successor"), plan.get("cluster_uuid"))
    authority_id = plan.get("authority_id")
    if (not isinstance(authority_id, str) or not authority_id.strip() or len(authority_id) > 256
            or any(not isinstance(v, str) or not _safe_name(v)
                   for v in (alias, source, successor))
            or not isinstance(cluster_uuid, str) or not cluster_uuid or source == successor):
        raise RolloverError("unsafe or incomplete generation plan identity")
    _identity(cluster, source, plan.get("source_uuid"), cluster_uuid)
    _identity(cluster, successor, plan.get("successor_uuid"), cluster_uuid)
    expected = source if state == "source" else successor
    if _alias_target(cluster, alias) != expected:
        raise RolloverError("alias no longer points to the expected sole generation")
    return source, successor


def plan_mutable_generation(cluster: Any, alias: str, source: str, source_uuid: str,
                            successor: str, successor_uuid: str, *, authority_id: str,
                            expected_cluster_uuid: str, operator_authorizer: Callable,
                            operator_fence: Callable) -> dict[str, Any]:
    """Create a read-only plan after explicit authorization and external fence."""
    if (not isinstance(authority_id, str) or not authority_id.strip() or len(authority_id) > 256
            or not isinstance(expected_cluster_uuid, str)
            or not expected_cluster_uuid or not isinstance(source_uuid, str) or not source_uuid
            or not isinstance(successor_uuid, str) or not successor_uuid):
        raise RolloverError("missing pinned authority, cluster, or UUID")
    if any(not _safe_name(value) for value in (alias, source, successor)) or source == successor:
        raise RolloverError("unsafe alias or concrete index name")
    plan = {"format": "palimpsest-opensearch-generation-plan-v1", "authority_id": authority_id,
            "cluster_uuid": expected_cluster_uuid, "alias": alias, "source": source,
            "source_uuid": source_uuid, "successor": successor, "successor_uuid": successor_uuid}
    with _context(operator_fence, plan, "exclusive operator fence"):
        if not callable(operator_authorizer) or operator_authorizer(plan) is not True:
            raise RolloverError("explicit operator authorization is required")
        _identity(cluster, source, source_uuid, expected_cluster_uuid)
        _identity(cluster, successor, successor_uuid, expected_cluster_uuid)
        if _alias_target(cluster, alias) != source:
            raise RolloverError("alias must point only to the pinned source")
        for index in (source, successor):
            if str(_settings(cluster, index).get("index.blocks.write", "false")).lower() != "true":
                raise RolloverError("both concrete indices must be write-blocked before planning")
        layout_digest = _equal_layouts(cluster, source, successor)
        count, digest = _equal_snapshots(cluster, source, successor)
        plan.update(record_count=count, content_sha256=digest, layout_sha256=layout_digest,
                    expected_binding=[source, source_uuid])
    return plan


def _swap_alias(cluster: Any, alias: str, expected: str, target: str) -> None:
    # Atomic cluster-state transaction; the exclusive operator fence is required
    # because OpenSearch does not offer compare-and-swap over an alias's full set.
    response = cluster.call("POST", "/_aliases", {"actions": [
        {"remove": {"index": expected, "alias": alias, "must_exist": True}},
        {"add": {"index": target, "alias": alias, "is_write_index": True}},
    ]})
    if not isinstance(response, dict) or response.get("acknowledged") is not True:
        raise RolloverError("atomic expected-source alias swap was not acknowledged")
    if _alias_target(cluster, alias) != target:
        raise RolloverError("alias swap readback is ambiguous or incorrect")


def activate_mutable_generation(cluster: Any, plan: dict[str, Any], *,
                                operator_authorizer: Callable, operator_fence: Callable) -> dict[str, Any]:
    """Revalidate full content, then atomically point the sole alias at successor."""
    with _context(operator_fence, plan, "exclusive operator fence"):
        if not callable(operator_authorizer) or operator_authorizer(plan) is not True:
            raise RolloverError("explicit activation authorization is required")
        source, successor = _validate_plan(cluster, plan, "source")
        _set_block(cluster, source, True)
        _set_block(cluster, successor, True)
        layout_digest = _equal_layouts(cluster, source, successor)
        if layout_digest != plan.get("layout_sha256"):
            raise RolloverError("stale activation plan: mapping/settings changed")
        try:
            count, digest = _equal_snapshots(cluster, source, successor)
        except RolloverError as exc:
            raise RolloverError(f"stale activation plan: {exc}") from exc
        if count != plan.get("record_count") or digest != plan.get("content_sha256"):
            raise RolloverError("stale activation plan: IDs/content changed")
        _swap_alias(cluster, plan["alias"], source, successor)
        _identity(cluster, source, plan["source_uuid"], plan["cluster_uuid"])
        _identity(cluster, successor, plan["successor_uuid"], plan["cluster_uuid"])
        if _equal_layouts(cluster, source, successor) != plan.get("layout_sha256"):
            raise RolloverError("post-swap mapping/settings verification failed; successor remains blocked")
        count, digest = _equal_snapshots(cluster, source, successor)
        if count != plan["record_count"] or digest != plan["content_sha256"]:
            raise RolloverError("post-swap content verification failed; successor remains blocked")
        _set_block(cluster, successor, False)
        if _alias_target(cluster, plan["alias"]) != successor:
            raise RolloverError("active alias readback changed after unblocking")
    return {"activated": True, "alias": plan["alias"], "active_index": successor,
            "active_uuid": plan["successor_uuid"], "source_retained_and_blocked": True,
            "record_count": plan["record_count"], "content_sha256": plan["content_sha256"]}


def rollback_mutable_generation(cluster: Any, plan: dict[str, Any], *,
                                operator_authorizer: Callable, operator_fence: Callable) -> dict[str, Any]:
    """Reverse alias only when old and active generations still equal the pinned plan."""
    with _context(operator_fence, plan, "exclusive operator fence"):
        if not callable(operator_authorizer) or operator_authorizer(plan) is not True:
            raise RolloverError("explicit rollback authorization is required")
        source, successor = _validate_plan(cluster, plan, "successor")
        _set_block(cluster, successor, True)
        _set_block(cluster, source, True)
        if _equal_layouts(cluster, source, successor) != plan.get("layout_sha256"):
            raise RolloverError("rollback refused: generation mapping/settings diverged")
        count, digest = _equal_snapshots(cluster, source, successor)
        if count != plan.get("record_count") or digest != plan.get("content_sha256"):
            raise RolloverError("rollback refused: generations diverged after activation")
        _swap_alias(cluster, plan["alias"], successor, source)
        _identity(cluster, source, plan["source_uuid"], plan["cluster_uuid"])
        _identity(cluster, successor, plan["successor_uuid"], plan["cluster_uuid"])
        if _equal_layouts(cluster, source, successor) != plan.get("layout_sha256"):
            raise RolloverError("post-rollback mapping/settings verification failed; source remains blocked")
        count, digest = _equal_snapshots(cluster, source, successor)
        if count != plan["record_count"] or digest != plan["content_sha256"]:
            raise RolloverError("post-rollback content verification failed; source remains blocked")
        _set_block(cluster, source, False)
        if _alias_target(cluster, plan["alias"]) != source:
            raise RolloverError("rollback alias readback changed after unblocking")
    return {"rolled_back": True, "alias": plan["alias"], "active_index": source,
            "active_uuid": plan["source_uuid"], "successor_retained_and_blocked": True,
            "record_count": plan["record_count"], "content_sha256": plan["content_sha256"]}
