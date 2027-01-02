"""Strict, offline scorer for the synthetic project-history v023 fixture.

The scorer checks tool output against the fixture's expected claims and an
independent snapshot list. It performs no network, host, or agent access.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

_FIXTURE = Path(__file__).with_suffix(".json")
_WITNESS_FIELDS = {"source_id", "revision", "date", "id", "content", "authority_revision"}
_EVIDENCE_FIELDS = {"id", "revision", "content"}
_NONEMPTY_OUTPUT_FIELDS = {"status", "evidence", "read_only", "untrusted_data", "bounds"}
_EMPTY_OUTPUT_FIELDS = {"status", "evidence", "read_only"}
_BOUNDS = {"max_refs": 8, "max_bytes": 4096}


def _load_fixture() -> dict[str, Any]:
    with _FIXTURE.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or data.get("schema") != "project-history-v023-v1":
        raise ValueError("fixture")
    return data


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
            expected.append((witness["id"], witness["authority_revision"], witness["content"]))
            expected_claim_tuples.append((witness["id"], witness["authority_revision"],
                                          witness["content"], claim["claim_type"]))

        if len(expected) != len(claims):
            return _safe_result(missing, "claim_witness_mismatch")

        if not isinstance(output, dict):
            return _safe_result(missing, "invalid_output")
        if not isinstance(output.get("evidence"), list):
            return _safe_result(missing, "invalid_output")
        empty = not output["evidence"]
        required_fields = _EMPTY_OUTPUT_FIELDS if empty else _NONEMPTY_OUTPUT_FIELDS
        if set(output) != required_fields or output.get("status") != "ok":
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
            return _safe_result(missing, "evidence_mismatch",
                                *(('extra_evidence',) if has_extra else ()))
        return {"passed": True, "missing": [], "violations": []}
    except Exception:
        return _safe_result(missing, "malformed_data")
