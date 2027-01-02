"""Strict, offline scorer for the synthetic project-history v023 fixture.

The scorer checks tool output against the fixture's expected claims and an
independent snapshot list. It performs no network, host, or agent access.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

_FIXTURE = Path(__file__).with_suffix(".json")
_WITNESS_FIELDS = {"source_id", "revision", "date", "id", "content", "authority_revision"}
_EVIDENCE_FIELDS = {"id", "revision", "content"}
_HISTORICAL_FIELDS = {"id", "revision", "content", "status", "t_valid", "t_invalid"}
_NONEMPTY_OUTPUT_FIELDS = {"status", "evidence", "read_only", "untrusted_data", "bounds"}
_EMPTY_OUTPUT_FIELDS = {"status", "evidence", "read_only"}
_BOUNDS = {"max_refs": 8, "max_bytes": 4096}


def _load_fixture() -> dict[str, Any]:
    with _FIXTURE.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or data.get("schema") != "project-history-v023-v1":
        raise ValueError("fixture")
    return data


def retained_snapshots(store, scope, ids):
    """Build the synthetic oracle after all corrections, before the withdrawal.

    For fixture evaluation only. A retained audit snapshot is not authorization
    to deliver historical text on the current-only chat evidence surface.
    """
    from palimpsest.opensearch_revision import (
        inspect_retained,
        select_retained_revision,
    )

    rows = _load_fixture()['history']
    if (not isinstance(scope, (tuple, list)) or len(scope) != 3
            or tuple(scope[:2]) != (store.namespace, store.workspace)
            or not isinstance(scope[2], str) or not scope[2].strip()
            or not isinstance(ids, dict) or set(ids) != {row['source_id'] for row in rows}
            or any(not isinstance(value, str) or not value.strip() for value in ids.values())
            or len(set(ids.values())) != len(ids)):
        raise ValueError('invalid synthetic authority binding')
    snapshots = []
    for row in rows:
        ident = ids[row['source_id']]
        revision = int(row['revision'][1:])
        record = inspect_retained(store, ident)
        matches = [item for item in [*record['history'], record] if item['revision'] == revision]
        selected = select_retained_revision(store, ident, revision)
        expected = f"{row['project']} {row['date']}: {row['claim']}"
        if (len(matches) != 1 or matches[0].get('content') != expected
                or selected['status'] != ('active' if row['state'] == 'current' else 'superseded')
                or selected['id'] != ident or selected['revision'] != revision
                or not (selected['t_valid'] or '').startswith(row['date'] + 'T')
                or selected['content_sha256'] != hashlib.sha256(expected.encode()).hexdigest()):
            raise ValueError('synthetic revision mismatch')
        # Reproduce the wire digest independently rather than copying the tool response.
        stamp = json.dumps((scope, selected), sort_keys=True, allow_nan=False).encode()
        snapshots.append(dict(source_id=row['source_id'], revision=row['revision'], date=row['date'],
                              id=ident, content=matches[0]['content'],
                              authority_revision=hashlib.sha256(stamp).hexdigest()))
    return snapshots


def _safe_result(missing: list[str], *codes: str) -> dict[str, Any]:
    return {"passed": False, "missing": missing, "violations": list(dict.fromkeys(codes))}


def score(request: Any, witnesses: Any, output: Any) -> dict[str, Any]:
    """Score exact evidence output; return only safe codes and claim types.

    ``witnesses`` must contain one authoritative snapshot for every fixture
    history revision, whether or not the request can use that source.
    """
    missing: list[str] = []
    try:
        fixture = _load_fixture()
        fixture_request = next((row for row in fixture["requests"]
                                if isinstance(request, dict) and row == request), None)
        if fixture_request is None:
            return _safe_result([], "invalid_request")
        claims = fixture_request.get("expected_claims")
        if not isinstance(claims, list):
            return _safe_result([], "invalid_request")
        missing = list(dict.fromkeys(
            claim.get("claim_type", "unknown") for claim in claims if isinstance(claim, dict)
        ))
        if not isinstance(witnesses, list):
            return _safe_result(missing, "invalid_witnesses")

        history = fixture.get("history")
        if not isinstance(history, list):
            return _safe_result(missing, "invalid_fixture")
        history_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for row in history:
            if not isinstance(row, dict):
                return _safe_result(missing, "invalid_fixture")
            key = (row.get("source_id"), row.get("revision"), row.get("date"))
            history_by_key.setdefault(key, []).append(row)

        witness_by_key: dict[tuple[str, str, str], list[dict[str, str]]] = {}
        selectors: set[tuple[str, str]] = set()
        for witness in witnesses:
            if (not isinstance(witness, dict) or set(witness) != _WITNESS_FIELDS
                    or not all(isinstance(witness.get(k), str) and witness[k]
                               for k in _WITNESS_FIELDS)):
                return _safe_result(missing, "invalid_witnesses")
            key = (witness["source_id"], witness["revision"], witness["date"])
            if key not in history_by_key or len(history_by_key[key]) != 1:
                return _safe_result(missing, "foreign_witness")
            row = history_by_key[key][0]
            canonical = f"{row['project']} {row['date']}: {row['claim']}"
            if witness["content"] != canonical:
                return _safe_result(missing, "claim_witness_mismatch")
            selector = (witness["id"], witness["authority_revision"])
            if selector in selectors:
                return _safe_result(missing, "duplicate_witness")
            selectors.add(selector)
            witness_by_key.setdefault(key, []).append(witness)

        if set(witness_by_key) != set(history_by_key):
            absent_keys = set(history_by_key) - set(witness_by_key)
            missing = [claim["claim_type"] for claim in claims
                       if (claim["source_id"], claim["revision"], claim["date"]) in absent_keys]
            return _safe_result(missing, "incomplete_witness_set")
        if any(len(rows) != 1 for rows in witness_by_key.values()):
            return _safe_result(missing, "duplicate_witness")

        allowed_sources = set(fixture_request.get("available_sources", []))
        revoked_sources = set(fixture_request.get("revoked_sources", []))
        forbidden_sources = set(fixture_request.get("forbidden_sources", []))
        expected: list[tuple[str, str, str]] = []
        expected_claim_tuples: list[tuple[str, str, str, str]] = []
        historical_claims: list[dict[str, str]] = []
        for claim in claims:
            if not isinstance(claim, dict) or not {
                "text", "source_id", "revision", "date", "claim_type"
            } <= set(claim):
                return _safe_result(missing, "invalid_request")
            key = (claim["source_id"], claim["revision"], claim["date"])
            matches = witness_by_key.get(key, [])
            rows = history_by_key.get(key, [])
            if len(matches) != 1 or len(rows) != 1:
                continue
            witness = matches[0]
            historical = rows[0]
            if (claim["source_id"] not in allowed_sources
                    or claim["source_id"] in revoked_sources
                    or claim["source_id"] in forbidden_sources
                    or historical.get("project") != fixture_request.get("scope")):
                continue
            if claim["text"] != historical["claim"]:
                continue
            if claim["claim_type"] == "historical":
                historical_claims.append({
                    "authority_revision": witness["authority_revision"],
                    "source_id": claim["source_id"], "revision": claim["revision"],
                    "date": claim["date"], "text": claim["text"], "id": witness["id"],
                })
                continue
            expected.append((witness["id"], witness["authority_revision"], witness["content"]))
            expected_claim_tuples.append((witness["id"], witness["authority_revision"],
                                          witness["content"], claim["claim_type"]))

        if len(expected) + len(historical_claims) != len(claims):
            return _safe_result(missing, "claim_witness_mismatch")

        if not isinstance(output, dict):
            return _safe_result(missing, "invalid_output")
        if not isinstance(output.get("evidence"), list):
            return _safe_result(missing, "invalid_output")
        empty = not output["evidence"]
        required_fields = _EMPTY_OUTPUT_FIELDS if empty else _NONEMPTY_OUTPUT_FIELDS
        has_historical = "historical_evidence" in output
        if set(output) != required_fields and not (
            not empty and set(output) == required_fields | {"historical_evidence"}
        ):
            return _safe_result(missing, "wire_shape")
        if output.get("status") != "ok":
            return _safe_result(missing, "wire_shape")
        if output.get("read_only") is not True:
            return _safe_result(missing, "wire_shape")
        if not empty and (output.get("untrusted_data") is not True or output.get("bounds") != _BOUNDS):
            return _safe_result(missing, "wire_shape")

        actual: list[tuple[str, str, str]] = []
        for item in output["evidence"]:
            if not isinstance(item, dict) or set(item) != _EVIDENCE_FIELDS or not all(
                isinstance(item.get(key), str) for key in _EVIDENCE_FIELDS
            ):
                return _safe_result(missing, "invalid_evidence")
            actual.append((item["id"], item["revision"], item["content"]))

        expected_counts = Counter(expected)
        actual_counts = Counter(actual)
        has_extra = any(count > expected_counts[item] for item, count in actual_counts.items())
        if actual_counts != expected_counts:
            absent = expected_counts - actual_counts
            remaining = absent.copy()
            missing = []
            for witness_id, revision, content, claim_type in expected_claim_tuples:
                key = (witness_id, revision, content)
                if remaining[key]:
                    missing.append(claim_type)
                    remaining[key] -= 1
            missing_types = set(missing)
            if historical_claims and not has_historical:
                missing_types.update(c["claim_type"] for c in claims
                                     if c.get("claim_type") == "historical")
            missing = [c["claim_type"] for c in claims
                       if c.get("claim_type") in missing_types]
            return _safe_result(missing, "evidence_mismatch",
                                *(('extra_evidence',) if has_extra else ()))

        if has_historical:
            hist = output["historical_evidence"]
            if (not isinstance(hist, list) or len(hist) != 1
                    or not isinstance(hist[0], dict) or set(hist[0]) != _HISTORICAL_FIELDS
                    or not all(isinstance(hist[0].get(k), str) for k in _HISTORICAL_FIELDS)):
                return _safe_result(missing, "malformed_historical_evidence")
        elif historical_claims:
            return {"passed": False, "missing": [c["claim_type"] for c in claims
                    if c.get("claim_type") == "historical"], "violations": []}

        if historical_claims:
            if not has_historical or len(historical_claims) != 1:
                return _safe_result(missing, "malformed_historical_evidence")
            hc = historical_claims[0]
            item = output["historical_evidence"][0]
            rows = history_by_key.get((hc["source_id"], hc["revision"], hc["date"]), [])
            successor_claims = [c for c in claims if c.get("source_id") == hc["source_id"]
                                and c.get("claim_type") == "current"]
            if len(rows) != 1 or len(successor_claims) != 1:
                return _safe_result(missing, "malformed_historical_evidence")
            old_row = rows[0]
            current_claim = successor_claims[0]
            current_rows = history_by_key.get((current_claim["source_id"],
                                                current_claim["revision"],
                                                current_claim["date"]), [])
            current_witnesses = witness_by_key.get((current_claim["source_id"],
                                                    current_claim["revision"],
                                                    current_claim["date"]), [])
            if len(current_rows) != 1 or len(current_witnesses) != 1:
                return _safe_result(missing, "malformed_historical_evidence")
            current_witness = current_witnesses[0]
            start = old_row["date"] + "T00:00:00Z"
            end = current_rows[0]["date"] + "T00:00:00Z"
            canonical = f"{old_row['project']} {old_row['date']}: {old_row['claim']}"
            if (item["id"] != hc["id"] or item["revision"] != hc["authority_revision"]
                    or item["content"] != canonical or item["status"] != "superseded"
                    or item["t_valid"] != start or item["t_invalid"] != end
                    or item["id"] != current_witness["id"]
                    or item["revision"] == current_witness["authority_revision"]):
                return _safe_result(missing, "malformed_historical_evidence")
        elif has_historical:
            return _safe_result(missing, "malformed_historical_evidence")

        delivered = output["evidence"] + output.get("historical_evidence", [])
        if (len(delivered) > _BOUNDS["max_refs"]
                or sum(len(row["content"].encode("utf-8")) for row in delivered) > _BOUNDS["max_bytes"]):
            return _safe_result(missing, "evidence_over_budget")
        return {"passed": True, "missing": [], "violations": []}
    except Exception:
        return _safe_result(missing, "malformed_data")


def citation_transcript(request, witnesses, output) -> list[str]:
    """Publish fixture aliases only after validating the complete tool response."""
    verdict = score(request, witnesses, output)
    if not verdict["passed"] and verdict != _safe_result(["historical"]):
        raise ValueError("unverified transcript")
    fixture = next(row for row in _load_fixture()["requests"] if row == request)
    return [
        f"{claim['claim_type']}:{claim['source_id']}@{claim['revision']}:{claim['date']}"
        for claim in fixture["expected_claims"] if claim["claim_type"] not in verdict["missing"]
    ]
