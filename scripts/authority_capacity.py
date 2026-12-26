#!/usr/bin/env python3
"""Read-only, content-free OpenSearch primary-shard capacity monitor."""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

try:
    from .authority_upgrade_backup import PREFIX, Cluster, parse_env
except ImportError:  # direct script execution
    from authority_upgrade_backup import PREFIX, Cluster, parse_env

GIB = 1024 ** 3
INDEX_RE = re.compile(r"[A-Za-z0-9._-]+\Z")


def safe_index(value: str) -> str:
    if not isinstance(value, str) or not INDEX_RE.fullmatch(value) or value in {".", ".."}:
        raise ValueError("unsafe index")
    return value


PROFILE_INDEX_RE = re.compile(r"palimpsest-vm-([a-z0-9]+)-authority-v1\Z")


def derive_candidate_index(authority_index: str) -> str:
    match = PROFILE_INDEX_RE.fullmatch(authority_index)
    if not match:
        raise ValueError("authority scope does not identify one exact VM profile")
    return safe_index(f"palimpsest-vm-{match.group(1)}-candidates-v1")


def candidate_report(cluster, authority_index: str, value: str | None, threshold: int) -> dict:
    try:
        index = safe_index(value) if value else derive_candidate_index(authority_index)
    except ValueError:
        return {"role": "candidate", "status": "alert", "alerts": ["candidate_scope_invalid"]}
    return fetch_stats(cluster, index, threshold, "candidate")


def evaluate_stats(response: dict, role: str, index: str, threshold: int) -> dict:
    result = {"role": role, "index": index, "primary_bytes": None, "largest_primary_bytes": None,
              "threshold_bytes": threshold, "status": "ok", "alerts": []}
    try:
        data = response[index]
        shards = data["shards"]
        total = data.get("_shards", {})
        primary = []
        for copies in shards.values():
            primary.extend(copy for copy in copies if copy.get("routing", {}).get("primary") is True)
        failed = int(total.get("failed", 0))
        successful = int(total.get("successful", len(shards)))
        shard_total = int(total.get("total", successful + failed + int(total.get("skipped", 0))))
        skipped = int(total.get("skipped", 0))
        stores_valid = bool(primary) and all(
            type(copy.get("store", {}).get("size_in_bytes")) is int
            and copy["store"]["size_in_bytes"] >= 0 for copy in primary)
        metadata_valid = (failed == 0 and skipped == 0 and successful + failed == shard_total
                          and len(primary) == len(shards))
        if not stores_valid or not metadata_valid:
            result["alerts"].append("partial_shards")
        else:
            sizes = [copy["store"]["size_in_bytes"] for copy in primary]
            result["primary_bytes"] = sum(sizes)
            result["largest_primary_bytes"] = max(sizes)
        if failed:
            result["failed_shards"] = failed
        if skipped:
            result["skipped_shards"] = skipped
    except (KeyError, TypeError, AttributeError, ValueError):
        result["alerts"].append("partial_shards")
    largest = result["largest_primary_bytes"]
    if largest is not None and largest >= threshold:
        result["alerts"].append("rollover")
    elif largest is not None and largest >= threshold * 0.8:
        result["alerts"].append("proactive_warning")
    result["status"] = "alert" if "partial_shards" in result["alerts"] else "rollover" if "rollover" in result["alerts"] else "warning" if result["alerts"] else "ok"
    return result


def fetch_stats(cluster, index: str, threshold: int, role: str) -> dict:
    try:
        response = cluster.call("GET", f"/{safe_index(index)}/_stats/store?level=shards")
    except Exception as exc:
        return {"role": role, "index": index, "primary_bytes": None, "threshold_bytes": threshold,
                "status": "alert", "alerts": ["stats_inaccessible"], "error_type": type(exc).__name__}
    try:
        # OpenSearch returns shard stats beneath indices[index].shards and puts
        # completeness counters at the response root.
        if not isinstance(response, dict):
            raise ValueError("invalid stats envelope")
        root_meta = response["_shards"]
        index_data = response["indices"][index]
        shards = index_data["shards"]
        counters = (root_meta["total"], root_meta["successful"], root_meta["failed"],
                    root_meta.get("skipped", 0))
        if any(type(value) is not int or value < 0 for value in counters):
            raise ValueError("invalid shard counters")
        total, successful, failed, skipped = counters
        if failed or skipped or successful + failed + skipped != total:
            return {"role": role, "index": index, "primary_bytes": None,
                    "threshold_bytes": threshold, "status": "alert", "alerts": ["partial_shards"],
                    **({"failed_shards": failed} if failed else {}),
                    **({"skipped_shards": skipped} if skipped else {})}
        assigned_copies = 0
        for copies in shards.values():
            if not isinstance(copies, list):
                raise ValueError("invalid shard copies")
            primaries = []
            for copy in copies:
                routing = copy.get("routing")
                if not isinstance(routing, dict) or type(routing.get("primary")) is not bool:
                    raise ValueError("invalid shard routing")
                if routing.get("state") == "UNASSIGNED":
                    if routing["primary"]:
                        raise ValueError("unassigned primary")
                    continue
                assigned_copies += 1
                if routing["primary"]:
                    primaries.append(copy)
            if len(primaries) != 1:
                raise ValueError("missing or duplicate primary")
        if assigned_copies != successful:
            raise ValueError("shard copy counts do not match")
        normalized = {index: {"shards": shards}}
        return evaluate_stats(normalized, role, index, threshold)
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        return {"role": role, "index": index, "primary_bytes": None, "threshold_bytes": threshold,
                "status": "alert", "alerts": ["partial_shards"]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", action="append", required=True, type=Path)
    parser.add_argument("--threshold-gib", type=float, default=10.0)
    args = parser.parse_args(argv)
    if not math.isfinite(args.threshold_gib) or args.threshold_gib <= 0:
        parser.error("--threshold-gib must be finite and positive")
    threshold = int(args.threshold_gib * GIB)
    reports = []
    for path in args.env_file:
        cluster = None
        try:
            env = parse_env(path)
            authority = safe_index(env[PREFIX + "INDEX"])
            cluster = Cluster(env)
            reports.append(fetch_stats(cluster, authority, threshold, "authority"))
            candidate = env.get(PREFIX + "CANDIDATE_INDEX")
            reports.append(candidate_report(cluster, authority, candidate, threshold))
        except Exception as exc:
            reports.append({"role": "scope", "status": "alert", "alerts": ["scope_inaccessible"], "error_type": type(exc).__name__})
        if cluster is None:
            continue
        try:
            allocation = cluster.call("GET", "/_cat/allocation?format=json&bytes=b")
            pressure = any(float(row.get("disk.percent", 0) or 0) >= 80 for row in allocation if isinstance(row, dict))
            if pressure:
                reports.append({"role": "cluster", "status": "alert", "alerts": ["disk_allocation_pressure"]})
        except Exception as exc:
            reports.append({"role": "cluster", "status": "alert", "alerts": ["allocation_inaccessible"], "error_type": type(exc).__name__})
    print(json.dumps({"version": 1, "reports": reports}, sort_keys=True))
    return 1 if any(row["status"] in {"alert", "rollover"} for row in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
