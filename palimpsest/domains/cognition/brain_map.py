"""Bounded query graph of recorded associations, never neural/live activity."""

import hashlib
import json
import re
import time
import uuid
from collections import deque

from palimpsest.domains.storage.security import CredentialRegistry
from palimpsest.store import validate_string


def _bound(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return value


def brain_map(
    store,
    query,
    *,
    principal,
    limit=10,
    max_nodes=100,
    max_edges=200,
    max_bytes=12000,
    include_bsc=False,
    include_activity=False,
    anchor_node=None,
    neighborhood_nodes=None,
    overview_page=None,
):
    """Only current lexical survivors; whole memory groups are omitted to fit.

    Byte boundary: json.dumps(result), default ensure_ascii=True, UTF-8.
    Transport envelopes and final model messages are not included in this cap.
    """
    CredentialRegistry.require(principal, "agent", store.workspace)
    if type(include_bsc) is not bool:
        raise ValueError("include_bsc must be a boolean")
    if type(include_activity) is not bool:
        raise ValueError("include_activity must be a boolean")
    if neighborhood_nodes is not None:
        _bound(neighborhood_nodes, "neighborhood_nodes", 1, 120)
        if include_activity:
            raise ValueError("neighborhood projection does not support activity")
    if anchor_node is not None:
        if neighborhood_nodes is None:
            raise ValueError("anchor_node requires neighborhood_nodes")
        if not isinstance(anchor_node, str) or not re.fullmatch(
            r"(?:memory|entity|citation|experimental_bsc):[0-9a-f]{64}", anchor_node
        ):
            raise ValueError("invalid graph anchor")
    validate_string(query, "query", min_len=0)
    overview = not query.strip()
    if overview_page is not None:
        _bound(overview_page, "overview_page", 1, 100000)
        if not overview:
            raise ValueError("overview_page requires an empty overview query")
    if overview and (include_activity or neighborhood_nodes is not None):
        raise ValueError("overview does not support query activity or neighborhood leases")
    if len(query.encode("utf-8")) > 8192:
        raise ValueError("query exceeds 8192 bytes")
    _bound(limit, "limit", 1, 20)
    _bound(max_nodes, "max_nodes", 2, 200)
    _bound(max_edges, "max_edges", 1, 400)
    _bound(max_bytes, "max_bytes", 1800, 50000)
    out = {
        "version": "brain-map-v1",
        "nodes": [],
        "edges": [],
        "counts": {"nodes": 0, "edges": 0},
        "truncated": False,
        "representations": {"experimental_bsc": "unavailable"},
        "live_activity": False,
        "exhaustive": False,
        "interpretation": "Recorded associations, not a biological or learned neural network.",
    }
    if overview:
        out["overview"] = {
            "version": "brain-overview-v1", "page": overview_page or 1,
            "has_more": False, "next_page": 100001, "source_count": 20,
            "shown_memories": 20, "omitted_groups": 0,
            "population": "current eligible authorized collection", "omitted_records": [],
        }
    if neighborhood_nodes is not None:
        # Reserve a worst-case metadata envelope before source-group admission.
        # Projection only removes nodes/edges and replaces these with shorter values.
        out["neighborhood"] = {
            "version": "server-neighborhood-v1",
            "anchor": "-" * 96,
            "node_limit": 120,
            "edge_limit": 240,
            "source_nodes": 200,
            "source_edges": 400,
            "source_truncated": False,
            "omitted_nodes": 200,
            "omitted_edges": 400,
            "status": "unavailable",
        }
    if include_activity:
        out["activity"] = {
            "version": "graph-activity-v1",
            "retention": "response_only",
            "stream": False,
            "events": [],
        }
    if include_bsc:
        out["representations"].update(
            experimental_bsc="computed_on_request", source_max_bytes=1024
        )
    seen = set()
    with store.read_session():
        lookahead = False
        consumed = 0
        if overview:
            from .brain_overview import overview_rows
            rows, lookahead = overview_rows(store, principal, overview_page or 1)
        else:
            rows = store.search(query, limit=limit, principal=principal)
        for row in rows:
            if row is None:
                consumed += 1
                continue
            scope = [store.namespace, row.get("workspace", store.workspace)]

            def node_id(kind, value, scope=scope):
                raw = json.dumps([*scope, kind, value], separators=(",", ":")).encode()
                return kind + ":" + hashlib.sha256(raw).hexdigest()

            mid = node_id("memory", row["id"])
            cid = node_id("citation", row["id"])
            nodes = [
                {
                    "id": mid,
                    "type": "memory",
                    "memory_id": row["id"],
                    "preview": row["content"][:160],
                    "lifecycle": {
                        "version": "memory-lifecycle-labels-v1",
                        **{
                            key: row.get(key)
                            for key in (
                                "status",
                                "provenance_status",
                                "stale_status",
                                "conflict_status",
                            )
                        },
                    },
                },
                {
                    "id": cid,
                    "type": "citation",
                    "content_sha256": row["provenance_hash"],
                },
            ]
            edges = [
                {
                    "source": mid,
                    "target": cid,
                    "relation": "provenance",
                    "basis": "recorded",
                }
            ]
            if include_bsc and len(row["content"].encode("utf-8")) > 1024:
                nodes[0]["bsc_status"] = "source_limit"
            elif include_bsc:
                from palimpsest.domains.bsc.holographic import DEFAULT_DIMENSIONS, encode_text

                content_sha256 = hashlib.sha256(row["content"].encode("utf-8")).hexdigest()
                bid = node_id(
                    "experimental_bsc",
                    [row["id"], "bsc-encode-text-v1", content_sha256],
                )
                nodes.append(
                    {
                        "id": bid,
                        "type": "experimental_bsc",
                        "encoding": "bsc-encode-text-v1",
                        "dimensions": DEFAULT_DIMENSIONS,
                        "vector_hex": format(encode_text(row["content"]), "02048x"),
                        "content_sha256": content_sha256,
                        "basis": "computed_on_request",
                        "retrieval_used": False,
                    }
                )
                edges.append(
                    {
                        "source": mid,
                        "target": bid,
                        "relation": "experimental_encoding",
                        "basis": "computed_on_request",
                    }
                )
            with store._connection() as db:
                entities = db.execute(
                    "SELECT entity_name FROM memory_entities WHERE memory_id=? ORDER BY entity_name LIMIT ?",
                    (row["id"], max_edges + 1),
                ).fetchall()
            for entity in entities:
                eid = node_id("entity", entity["entity_name"])
                if eid not in seen:
                    nodes.append(
                        {
                            "id": eid,
                            "type": "entity",
                            "label": entity["entity_name"][:160],
                        }
                    )
                edges.append(
                    {
                        "source": mid,
                        "target": eid,
                        "relation": "tagged_entity",
                        "basis": "recorded",
                    }
                )
            candidate = dict(
                out, nodes=out["nodes"] + nodes, edges=out["edges"] + edges
            )
            candidate["counts"] = {
                "nodes": len(candidate["nodes"]),
                "edges": len(candidate["edges"]),
            }
            if include_activity:
                try:
                    observed = time.time()
                    candidate["activity"] = dict(
                        out["activity"],
                        events=[
                            {
                                "id": uuid.uuid4().hex,
                                "operation_class": "graph_read",
                                "phase": "selected_for_response",
                                "occurred_at": observed,
                                "expires_at": observed + 10,
                                "node_ids": [node["id"] for node in candidate["nodes"]],
                                "mutation_committed": False,
                                "retrieval_path": False,
                            }
                        ],
                    )
                except Exception:
                    # Optional observation cannot change a successful graph read.
                    candidate["activity"] = dict(out["activity"], events=[])
            # Reserve the longer false literal; changing truncated to true cannot grow it.
            if (
                candidate["counts"]["nodes"] > max_nodes
                or candidate["counts"]["edges"] > max_edges
                or len(json.dumps(candidate).encode("utf-8")) > max_bytes
            ):
                out["truncated"] = True
                if overview:
                    if any(n["type"] == "memory" for n in out["nodes"]):
                        break  # Retry this complete group at the next continuation.
                    # A single oversized group is explicitly inspectable, never skipped silently.
                    out["overview"]["omitted_records"].append({"memory_id":row["id"]})
                    consumed += 1
                    break
                continue
            out = candidate
            consumed += 1
            seen.update(n["id"] for n in nodes)
        if overview:
            more = consumed < len(rows) or lookahead
            out["overview"].update(
                source_count=consumed,
                shown_memories=sum(n["type"] == "memory" for n in out["nodes"]),
                has_more=more,
                next_page=(overview_page or 1) + consumed if more else None,
                omitted_groups=len(out["overview"]["omitted_records"]),
            )
            if len(json.dumps(out).encode("utf-8")) > max_bytes:
                raise ValueError("Overview metadata exceeds response budget")
        if neighborhood_nodes is not None:
            out = _project_neighborhood(out, anchor_node, neighborhood_nodes)
    return out


def _project_neighborhood(source, anchor, node_limit):
    """BFS only over this request's admitted <=200 nodes/400 original edges.

    No cache, whole-store expansion or hidden-neighbor lookup. A larger allowance
    repeats current authorization, not a stable historical paging snapshot.
    """
    by_id = {node["id"]: node for node in source["nodes"]}
    if anchor is None:
        anchor = next(iter(by_id), None)
    available = anchor in by_id
    adjacency = {ident: set() for ident in by_id}
    for edge in source["edges"]:
        adjacency[edge["source"]].add(edge["target"])
        adjacency[edge["target"]].add(edge["source"])
    queue = deque([anchor] if available else [])
    seen = set(queue)
    selected = []
    while queue and len(selected) < node_limit:
        ident = queue.popleft()
        selected.append(ident)
        for neighbor in sorted(adjacency[ident]):
            if neighbor not in seen:
                seen.add(neighbor)
                queue.append(neighbor)
    members = set(selected)
    edges = [
        e for e in source["edges"] if e["source"] in members and e["target"] in members
    ][:240]
    out = dict(source, nodes=[by_id[i] for i in selected], edges=edges)
    out["counts"] = {"nodes": len(selected), "edges": len(edges)}
    out["truncated"] = (
        source["truncated"]
        or len(selected) != len(by_id)
        or len(edges) != len(source["edges"])
    )
    out["neighborhood"] = {
        "version": "server-neighborhood-v1",
        "anchor": anchor if available else None,
        "node_limit": node_limit,
        "edge_limit": 240,
        "source_nodes": len(by_id),
        "source_edges": len(source["edges"]),
        "source_truncated": source["truncated"],
        "omitted_nodes": len(by_id) - len(selected),
        "omitted_edges": len(source["edges"]) - len(edges),
        "status": "available" if available else "unavailable",
    }
    return out
