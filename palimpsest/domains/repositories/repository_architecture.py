"""Snapshot-bound static observations and opt-in pending architecture notes."""
import hashlib
import json
import os

MAX_ARCHITECTURE_OBSERVATIONS = 20
MAX_MANUAL_STATEMENTS = 10
MAX_MANUAL_STATEMENT_CHARS = 1000


def _scope_snapshot(index, db, path, snapshot_id, principal):
    from .repository_history import _decode_coverage, snapshot_manifest

    root = os.path.realpath(path)
    repository = db.execute(
        "SELECT id FROM code_repositories WHERE path=?", (root,)
    ).fetchone()
    if repository is None:
        raise ValueError("repository is not registered in the current workspace")
    active = db.execute(
        "SELECT 1 FROM code_repository_scopes WHERE repository_id=? AND namespace=? AND workspace=?",
        (repository["id"], index.store.namespace, index.store.workspace),
    ).fetchone()
    if active is None:
        raise PermissionError("repository is not available in the current workspace")
    snapshot = snapshot_manifest(snapshot_id, principal, db, index.store)
    if snapshot is None:
        raise ValueError("snapshot is unavailable, expired, or outside the current owner scope")
    header = snapshot["snapshot"]
    identity = hashlib.sha256(os.fsencode(root)).hexdigest()
    if header["repository_id"] != repository["id"] or header["repository_identity"] != identity:
        raise PermissionError("snapshot does not belong to this repository and scope")
    coverage = _decode_coverage(header["coverage_json"])
    if coverage.get("status") == "unknown":
        raise ValueError("snapshot coverage is unavailable")
    if coverage.get("policy_fingerprint") != index._exclusion_policy_receipt()["fingerprint"]:
        from .code_index import ExclusionPolicyRefreshRequired
        raise ExclusionPolicyRefreshRequired()
    return root, snapshot, coverage


def _observations(index, snapshot, limit):
    from .code_index import _exclusion_reason

    files = {row["path"]: row for row in snapshot["files"]}
    edges = sorted(
        (row for row in snapshot["edges"]
         if row["relation"] == "import" and row["resolution"] == "resolved"
         and row["target_path"] in files and row["source_path"] in files),
        key=lambda row: (row["source_path"], row["line"], row["target_path"], row["edge_key"]),
    )
    observations = []
    for row in edges:
        if (_exclusion_reason(row["source_path"]) is not None
                or _exclusion_reason(row["target_path"]) is not None):
            continue
        source = files[row["source_path"]]
        target = files[row["target_path"]]
        observations.append({
            "observation_id": row["edge_key"],
            "type": "indexed_static_import",
            "source": {"path": row["source_path"], "line": row["line"],
                       "content_sha256": source["content_sha256"]},
            "target": {"path": row["target_path"],
                       "content_sha256": target["content_sha256"]},
            "evidence_scope": "resolved_static_import_edge_in_index_snapshot",
        })
        if len(observations) >= limit:
            break
    return observations


def preview(index, path, snapshot_id, principal=None, limit=20):
    if type(limit) is not int or not 1 <= limit <= MAX_ARCHITECTURE_OBSERVATIONS:
        raise ValueError(f"limit must be an integer between 1 and {MAX_ARCHITECTURE_OBSERVATIONS}")
    with index._conn(write=False) as db:
        root, snapshot, coverage = _scope_snapshot(index, db, path, snapshot_id, principal)
    header = snapshot["snapshot"]
    observations = _observations(index, snapshot, limit + 1)
    truncated = len(observations) > limit
    observations = observations[:limit]
    return {
        "status": "read_only_preview",
        "repository": root,
        "snapshot": {key: header[key] for key in ("snapshot_id", "revision", "branch", "manifest_sha256")},
        "manifest_state": header["manifest_state"],
        "index_coverage": coverage,
        "observation_basis": "resolved_static_import_edges",
        "structured_observations": observations,
        "observation_count_returned": len(observations),
        "observation_limit": limit,
        "truncated": truncated,
        "generated_architecture_claims": [],
        "manual_architecture_statements": [],
        "source_text_read": False,
        "comment_text_used": False,
        "durable_memory_changes": 0,
    }


def propose(index, path, snapshot_id, observation_ids, manual_statements, principal=None):
    if (not isinstance(observation_ids, list) or not 1 <= len(observation_ids) <= MAX_MANUAL_STATEMENTS
            or any(not isinstance(item, str) or not 1 <= len(item) <= 64 for item in observation_ids)):
        raise ValueError("observation_ids must contain 1 to 10 bounded IDs")
    if (not isinstance(manual_statements, list) or not 1 <= len(manual_statements) <= MAX_MANUAL_STATEMENTS
            or len(manual_statements) != len(observation_ids)
            or any(not isinstance(item, str) or not item.strip()
                   or len(item) > MAX_MANUAL_STATEMENT_CHARS for item in manual_statements)
            or len(set(manual_statements)) != len(manual_statements)):
        raise ValueError("manual_statements must contain 1 to 10 bounded statements, one per observation")

    with index._conn(write=False) as db:
        _root, snapshot, coverage = _scope_snapshot(index, db, path, snapshot_id, principal)
    header = snapshot["snapshot"]
    observations = _observations(index, snapshot, MAX_ARCHITECTURE_OBSERVATIONS)
    by_id = {item["observation_id"]: item for item in observations}
    if len(set(observation_ids)) != len(observation_ids) or any(item not in by_id for item in observation_ids):
        raise ValueError("each manual statement must cite a current structured observation")
    selected = [by_id[item] for item in observation_ids]
    binding = {
        "snapshot_id": header["snapshot_id"],
        "repository_identity": header["repository_identity"],
        "revision": header["revision"],
        "branch": header["branch"],
        "manifest_sha256": header["manifest_sha256"],
        "index_coverage": coverage,
        "observations": selected,
        "source_bytes_included": False,
    }
    content = json.dumps(binding, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    from palimpsest.domains.review.candidate_capture import MAX_CONTENT
    if len(content) > MAX_CONTENT:
        raise ValueError("selected observation evidence exceeds the bounded proposal receipt")
    request_fingerprint = hashlib.sha256(
        json.dumps({"binding": binding, "statements": manual_statements},
                   ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    source = f"code-architecture:{header['snapshot_id']}:{request_fingerprint}"
    from palimpsest.domains.review.candidate_capture import propose_candidates
    with index.store.transaction() as db:
        # Re-admit the exact retained evidence under the same writer lock as
        # candidate creation. Withdrawal or expiry after preview cannot leave
        # a newly enqueued proposal supported by unavailable scope evidence.
        _current_root, current_snapshot, current_coverage = _scope_snapshot(
            index, db, path, snapshot_id, principal
        )
        if (current_snapshot["snapshot"]["manifest_sha256"] != header["manifest_sha256"]
                or current_coverage != coverage):
            raise ValueError("architecture snapshot evidence changed before admission")
        receipt = propose_candidates(
            index.store, content=content, source=source, facts=manual_statements,
            category="general", principal=principal,
        )
        if receipt.get("enqueued_count", 0):
            enriched = []
            for candidate in receipt["candidates"]:
                row = db.execute(
                    "SELECT status,provenance,source_turn_id FROM semantic_candidates "
                    "WHERE id=? AND namespace=? AND workspace=?",
                    (candidate["id"], index.store.namespace, index.store.workspace),
                ).fetchone()
                if row is None or row["source_turn_id"] != receipt["source_turn_id"]:
                    raise PermissionError("architecture proposal evidence is unavailable")
                try:
                    provenance = json.loads(row["provenance"] or "{}")
                except (ValueError, TypeError, RecursionError):
                    raise ValueError("architecture proposal provenance is unavailable") from None
                note = {
                    "statement_origin": "caller_authored_manual_architecture_statement",
                    "claim_support_status": "unverified_requires_human_review",
                    "snapshot_binding": {
                        key: binding[key] for key in (
                            "snapshot_id", "repository_identity", "revision", "branch", "manifest_sha256",
                        )
                    },
                    "cited_observations": selected,
                    "source_bytes_included": False,
                }
                if "architecture_note" in provenance and provenance["architecture_note"] != note:
                    raise ValueError("architecture candidate is already bound to different evidence")
                if row["status"] != "pending" and "architecture_note" not in provenance:
                    raise ValueError("architecture candidate is no longer pending")
                provenance["architecture_note"] = note
                encoded_provenance = json.dumps(provenance, ensure_ascii=True, sort_keys=True,
                                                separators=(",", ":"))
                db.execute(
                    "UPDATE semantic_candidates SET provenance=? WHERE id=? AND status='pending'",
                    (encoded_provenance, candidate["id"]),
                )
                enriched.append(dict(candidate, provenance=encoded_provenance))
            receipt["candidates"] = enriched
    candidate_statuses = [item.get("status") for item in receipt.get("candidates", [])]
    all_pending = bool(candidate_statuses) and all(status == "pending" for status in candidate_statuses)
    return {
        **receipt,
        "status": "pending_review" if all_pending else receipt.get("status"),
        "statement_origin": "caller_authored_manual_architecture_statement",
        "claim_support_status": "unverified_requires_human_review",
        "snapshot_binding": {key: binding[key] for key in (
            "snapshot_id", "repository_identity", "revision", "branch", "manifest_sha256",
        )},
        "cited_observations": selected,
        "generated_architecture_claims": [],
        "all_claims_pending": all_pending,
        "durable_facts_created": 0,
    }
