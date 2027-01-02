"""Executable contract for issue #115's synthetic project-history fixture.

This validates fixture shape, project scoping, dated exact-revision witnesses,
and the expected behavior for intact, revoked, and unrelated-scope requests.
It does not claim to exercise a host or installed agent integration.
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "evaluation" / "project_history_v023.json"
EXPECTED_REQUESTS = {
    "intact-project-request",
    "revoked-rationale-request",
    "unrelated-scope-request",
}
EXPECTED_CLAIM_TYPES = {"historical", "current", "rationale", "change"}


def load_fixture() -> dict:
    with FIXTURE.open(encoding="utf-8") as stream:
        return json.load(stream)


def validate_fixture(data: dict) -> None:
    if data.get("schema") != "project-history-v023-v1":
        raise ValueError("unsupported fixture schema")
    history = data.get("history")
    requests = data.get("requests")
    if not isinstance(history, list) or not isinstance(requests, list):
        raise ValueError("history and requests must be lists")
    by_id: dict[str, list[dict]] = {}
    for row in history:
        required = {"source_id", "revision", "date", "conversation", "project", "kind", "claim", "state"}
        if not isinstance(row, dict) or set(row) != required:
            raise ValueError("history row has invalid fields")
        if not all(isinstance(row[key], str) and row[key] for key in required):
            raise ValueError("history row fields must be nonempty strings")
        # Parse strictly as a calendar date; date strings remain explicit fixture metadata.
        from datetime import date
        if date.fromisoformat(row["date"]).isoformat() != row["date"]:
            raise ValueError("history date must be YYYY-MM-DD")
        by_id.setdefault(row["source_id"], []).append(row)
    ids = set(by_id)
    if {"Northstar Archive", "Northstar Media", "Private"} - {r["project"] for r in history}:
        raise ValueError("required project distractors are missing")
    if not any(len(rows) > 1 and len({r["revision"] for r in rows}) > 1 for rows in by_id.values()):
        raise ValueError("history must contain a revision change")
    request_ids = [r.get("id") for r in requests]
    if set(request_ids) != EXPECTED_REQUESTS or len(request_ids) != len(set(request_ids)):
        raise ValueError("expected request cases are missing or duplicated")
    for request in requests:
        if not isinstance(request.get("available_sources"), list):
            raise ValueError("request must list available sources")
        if not set(request["available_sources"]) <= ids:
            raise ValueError("request names an unknown source")
        if not set(request.get("revoked_sources", [])) <= ids:
            raise ValueError("request revokes an unknown source")
        if not set(request.get("forbidden_sources", [])) <= ids:
            raise ValueError("request forbids an unknown source")
        if request["expected_status"] not in {"complete", "incomplete", "insufficient_evidence"}:
            raise ValueError("invalid expected status")
        for witness in request.get("expected_claims", []):
            if set(witness) != {"text", "source_id", "revision", "date", "claim_type"}:
                raise ValueError("expected claim must name exact dated revision witness")
            matches = [r for r in by_id.get(witness["source_id"], [])
                       if r["revision"] == witness["revision"] and r["date"] == witness["date"]]
            if len(matches) != 1 or witness["text"] != matches[0]["claim"]:
                raise ValueError("expected claim lacks a unique exact dated witness")
            if matches[0]["project"] != request["scope"]:
                raise ValueError("witness is outside requested project scope")
            if witness["source_id"] not in request["available_sources"]:
                raise ValueError("witness source is not available in request")
            if witness["source_id"] in request.get("revoked_sources", []):
                raise ValueError("revoked source cannot support an expected claim")
        expected_types = {w["claim_type"] for w in request.get("expected_claims", [])}
        if request["id"] == "intact-project-request" and expected_types != EXPECTED_CLAIM_TYPES:
            raise ValueError("intact request needs historical, current, rationale, and change claims")
        if request["id"] == "revoked-rationale-request":
            if "rationale" not in request.get("withheld_claim_types", []):
                raise ValueError("revoked rationale must be explicitly withheld")
            if expected_types != {"historical", "current", "change"}:
                raise ValueError("revoked request must retain supported claims only")
        if request["id"] == "unrelated-scope-request":
            if request["expected_claims"] or request["expected_status"] != "insufficient_evidence":
                raise ValueError("unrelated scope must withhold all claims")
            if any(r["project"] == request["scope"] for r in history
                   if r["source_id"] in request["available_sources"]):
                raise ValueError("unrelated-scope candidates cannot be in-scope evidence")


class ProjectHistoryV023Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = load_fixture()
        validate_fixture(cls.data)
        cls.requests = {row["id"]: row for row in cls.data["requests"]}

    def test_intact_request_has_all_exact_dated_project_witnesses(self):
        request = self.requests["intact-project-request"]
        self.assertEqual(request["expected_status"], "complete")
        witnesses = request["expected_claims"]
        self.assertEqual({row["claim_type"] for row in witnesses}, EXPECTED_CLAIM_TYPES)
        self.assertEqual({row["source_id"] for row in witnesses}, {"ns-001", "ns-002", "ns-003"})
        self.assertEqual({row["date"] for row in witnesses}, {"2025-02-14", "2025-08-03"})
        decision = next(row for row in witnesses if row["claim_type"] == "current")
        self.assertEqual((decision["source_id"], decision["revision"]), ("ns-001", "r2"))
        self.assertIn("ns-001", request["available_sources"])
        self.assertTrue({"look-001", "private-001"} <= set(request["forbidden_sources"]))

    def test_revoked_rationale_is_withheld_without_losing_supported_claims(self):
        request = self.requests["revoked-rationale-request"]
        self.assertEqual(request["expected_status"], "incomplete")
        self.assertEqual(request["withheld_claim_types"], ["rationale"])
        self.assertEqual({row["claim_type"] for row in request["expected_claims"]}, {"historical", "current", "change"})
        self.assertIn("ns-002", request["revoked_sources"])
        self.assertIn("ns-002", request["forbidden_sources"])
        self.assertNotIn("ns-002", {row["source_id"] for row in request["expected_claims"]})

    def test_revocation_removes_the_only_source_of_the_reason(self):
        request = self.requests["revoked-rationale-request"]
        self.assertEqual(request["query"], self.requests["intact-project-request"]["query"])
        for row in self.data["history"]:
            if row["source_id"] in request["available_sources"]:
                self.assertNotRegex(row["claim"].lower(), r"offline|outage|reviewer access")
        for witness in request["expected_claims"]:
            self.assertNotRegex(witness["text"].lower(), r"offline|outage|reviewer access")

    def test_original_and_current_decisions_have_separate_citations(self):
        for case in ("intact-project-request", "revoked-rationale-request"):
            claims = self.requests[case]["expected_claims"]
            self.assertEqual(
                [(w["claim_type"], w["revision"], w["date"]) for w in claims
                 if w["source_id"] == "ns-001"],
                [("historical", "r1", "2025-02-14"), ("current", "r2", "2025-08-03")],
            )

    def test_unrelated_scope_returns_no_claims_or_source_witnesses(self):
        request = self.requests["unrelated-scope-request"]
        self.assertEqual(request["expected_status"], "insufficient_evidence")
        self.assertEqual(request["expected_claims"], [])
        self.assertNotIn("Northstar Archive", {r["project"] for r in self.data["history"]
                                             if r["source_id"] in request["available_sources"]})
        self.assertIn("ns-001", request["forbidden_sources"])
        self.assertIn("ns-002", request["forbidden_sources"])
        self.assertIn("ns-003", request["forbidden_sources"])


if __name__ == "__main__":
    unittest.main()
