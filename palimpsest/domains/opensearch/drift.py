"""Bounded, read-only inspection of OpenSearch vector materializations.

SQLite remains authoritative. This report never repairs, backfills, deletes, or
adopts backend records; all backend calls are GETs and are bounded by the sample
limit plus four identity checks.
"""

from __future__ import annotations

import hashlib
import json
import os

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.vector_identity import GENERATION_POLICY, compatible
from palimpsest.vector_lifecycle import lifecycle_for

MAX_SAMPLE = 200


def configured_embedding_model_id(environ=None):
    """Read the selected remote embedding model without constructing or calling a provider."""
    env = os.environ if environ is None else environ
    raw_enabled = env.get("PALIMPSEST_EMBEDDING_ENABLED", "1")
    if not isinstance(raw_enabled, str):
        return None
    if raw_enabled.strip().lower() in {"0", "false", "no"}:
        return None
    if not isinstance(env.get("REMOTE_GPU_EMBEDDING_URL"), str) or not env.get("REMOTE_GPU_EMBEDDING_URL", "").strip():
        return None
    model = env.get("REMOTE_GPU_EMBEDDING_MODEL")
    if not isinstance(model, str) or not model.strip() or len(model) > 512:
        return None
    return model


def audit_materializations(
    store, backend, *, sample_limit=50, principal=None, expected_model_id=None
):
    """Compare a deterministic scoped sample of receipts with the live index."""
    if type(sample_limit) is not int or not 1 <= sample_limit <= MAX_SAMPLE:
        raise ValueError(f"sample_limit must be an integer from 1 to {MAX_SAMPLE}")
    if backend is not None and type(backend) is not NativeOpenSearchVectorStore:
        raise ValueError("OpenSearch backend required")
    if expected_model_id is not None and (
        not isinstance(expected_model_id, str)
        or not expected_model_id.strip()
        or len(expected_model_id) > 512
    ):
        raise ValueError("invalid expected embedding model identity")

    lifecycle = lifecycle_for(backend) if backend is not None else None
    if backend is not None and (lifecycle is None or not lifecycle.remote):
        raise ValueError("OpenSearch lifecycle unavailable")

    scope, scope_params = store._candidate_scope_sql(principal)
    with store._connection() as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vector_materializations'"
        ).fetchone():
            return {
                "contract_version": "opensearch-drift-audit-v1",
                "status": "unknown",
                "scope": {"namespace": store.namespace, "workspace": store.workspace},
                "read_budget": {
                    "materialization_rows": sample_limit,
                    "backend_requests": 0,
                },
                "sampled": 0,
                "truncated": False,
                "schema_status": "unknown",
                "counts": {"healthy": 0, "drift": 0, "unknown": 0},
                "unknown_reason": "materialization_receipts_unavailable",
                "findings": [],
                "automatic_mutation": False,
            }
        rows = db.execute(
            """SELECT m.id,m.content,m.namespace,m.workspace,m.vector_revision,
                      v.target_id,v.write_generation,v.satisfied_generation
               FROM memories m JOIN vector_materializations v ON v.fact_id=m.id
               WHERE """
            + scope
            + " AND m.status='active' AND m.t_invalid IS NULL "
            "AND COALESCE(m.stale_status,'current')='current' "
            "AND m.source!='canary' "
            "AND m.category NOT IN ('secret','prompt_injection','do_not_remember','deleted','query_negative') "
            "AND (COALESCE(m.memory_type,'fact')!='preference' OR m.preference_state='active') "
            "AND NOT EXISTS (SELECT 1 FROM retention r WHERE r.fact_id=m.id "
            "AND r.expires_at IS NOT NULL AND (palimpsest_instant(r.expires_at) IS NULL "
            "OR palimpsest_instant(r.expires_at)<=palimpsest_instant(strftime('%Y-%m-%dT%H:%M:%fZ','now')))) "
            "ORDER BY m.id,v.target_id LIMIT ?",
            (*scope_params, sample_limit),
        ).fetchall()
        authorized = []
        for row in rows:
            try:
                store._get(db, row["id"], owning=True, principal=principal)
            except ValueError:
                continue
            authorized.append(dict(row))

    target_id = None
    if authorized:
        try:
            target_id = lifecycle.identity() if lifecycle is not None else None
        except Exception:
            target_id = None
    findings = []
    for row in authorized:
        finding = {
            "memory_id": row["id"],
            "classification": "unknown",
            "reason": "not_checked",
            "receipt_target_match": None,
            "receipt_generation_match": row["satisfied_generation"]
            == row["write_generation"],
            "source_fingerprint_match": None,
        }
        if backend is None:
            finding["reason"] = "backend_not_configured"
        elif target_id is None:
            finding["reason"] = "backend_identity_unavailable"
        elif expected_model_id is None:
            finding["reason"] = "embedding_model_unavailable"
        elif row["write_generation"].startswith("opensearch-inflight:"):
            finding["reason"] = "write_outcome_uncertain"
        elif row["target_id"] != target_id:
            finding["reason"] = "materialization_target_changed"
            finding["receipt_target_match"] = False
        else:
            try:
                record = backend._lifecycle_audit_get(row["id"])
                if record is None:
                    finding.update(
                        classification="drift",
                        reason="materialization_missing",
                        receipt_target_match=True,
                        source_fingerprint_match=False,
                    )
                else:
                    metadata = record[1]
                    expected = {
                        "model_id": expected_model_id,
                        "dimension": backend.dimension,
                        "normalized": True,
                        "content_sha256": hashlib.sha256(
                            row["content"].encode()
                        ).hexdigest(),
                        "namespace": row["namespace"],
                        "workspace": row["workspace"],
                        "source_revision": row["vector_revision"] or "",
                        "generation_policy": GENERATION_POLICY,
                    }
                    if (
                        not isinstance(metadata, dict)
                        or not isinstance(metadata.get("model_id"), str)
                        or not metadata["model_id"].strip()
                    ):
                        finding.update(
                            classification="drift", reason="model_identity_missing"
                        )
                    elif metadata["model_id"] != expected_model_id:
                        finding.update(
                            classification="drift",
                            reason="model_identity_mismatch",
                            receipt_target_match=True,
                            source_fingerprint_match=False,
                        )
                    elif not compatible(record, expected):
                        finding.update(
                            classification="drift",
                            reason="source_fingerprint_mismatch",
                            receipt_target_match=True,
                            source_fingerprint_match=False,
                        )
                    elif row["satisfied_generation"] != row["write_generation"]:
                        finding.update(
                            reason="receipt_generation_unsatisfied",
                            receipt_target_match=True,
                            source_fingerprint_match=True,
                        )
                    else:
                        finding.update(
                            classification="healthy",
                            reason="receipt_and_source_match",
                            receipt_target_match=True,
                            source_fingerprint_match=True,
                        )
            except Exception:
                finding["reason"] = "backend_read_unavailable"
        findings.append(finding)

    identity_after = None
    if target_id is not None:
        try:
            identity_after = lifecycle.identity()
        except Exception:
            identity_after = None
    identity_stable = target_id is not None and identity_after == target_id
    if target_id is not None and not identity_stable and findings:
        for finding in findings:
            finding.update(
                classification="unknown",
                reason="backend_identity_changed_during_audit",
                receipt_target_match=None,
                source_fingerprint_match=None,
            )

    counts = {
        state: sum(item["classification"] == state for item in findings)
        for state in ("healthy", "drift", "unknown")
    }
    status = (
        "unknown"
        if counts["unknown"] or not findings
        else "drift"
        if counts["drift"]
        else "healthy"
    )
    return {
        "contract_version": "opensearch-drift-audit-v1",
        "status": status,
        "scope": {"namespace": store.namespace, "workspace": store.workspace},
        "read_budget": {
            "materialization_rows": sample_limit,
            "backend_requests": sample_limit + 4,
        },
        "sampled": len(findings),
        "truncated": len(rows) == sample_limit,
        "schema_status": "verified" if identity_stable else "unknown",
        "identity_stable_during_sample": identity_stable,
        **(
            {"unknown_reason": "no_materializations_in_scope"}
            if not findings
            else {"unknown_reason": "backend_not_configured"}
            if backend is None
            else {"unknown_reason": "backend_identity_unavailable"}
            if target_id is None
            else {}
        ),
        **(
            {
                "required_schema_fingerprint": hashlib.sha256(
                    json.dumps(
                        backend._field_mapping(),
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
            }
            if backend is not None
            else {}
        ),
        "counts": counts,
        "findings": findings,
        "automatic_mutation": False,
    }
