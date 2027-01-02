"""Strict offline tests for the synthetic v023 evidence scorer."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from evaluation.project_history_v023 import score

FIXTURE = Path(__file__).resolve().parents[1] / "evaluation" / "project_history_v023.json"


def load_fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def snapshots(data):
    return [
        {
            "source_id": row["source_id"],
            "revision": row["revision"],
            "date": row["date"],
            "id": f"snapshot:{row['source_id']}",
            "content": f"{row['project']} {row['date']}: {row['claim']}",
            "authority_revision": f"authority-{row['revision']}",
        }
        for row in data["history"]
    ]


def expected_output(request, witnesses):
    evidence = []
    for claim in request["expected_claims"]:
        if claim["claim_type"] == "historical":
            continue
        witness = next(row for row in witnesses if (
            row["source_id"], row["revision"], row["date"]
        ) == (claim["source_id"], claim["revision"], claim["date"]))
        evidence.append({
            "id": witness["id"],
            "revision": witness["authority_revision"],
            "content": witness["content"],
        })
    historical = []
    for claim in request["expected_claims"]:
        if claim["claim_type"] != "historical":
            continue
        witness = next(row for row in witnesses if (
            row["source_id"], row["revision"], row["date"]
        ) == (claim["source_id"], claim["revision"], claim["date"]))
        historical.append({"id": witness["id"], "revision": witness["authority_revision"],
                           "content": witness["content"], "status": "superseded",
                           "t_valid": claim["date"] + "T00:00:00Z",
                           "t_invalid": next(c["date"] for c in request["expected_claims"]
                                             if c["source_id"] == claim["source_id"]
                                             and c["claim_type"] == "current") + "T00:00:00Z"})
    result = {"status": "ok", "evidence": evidence, "read_only": True,
              "untrusted_data": True, "bounds": {"max_refs": 8, "max_bytes": 4096}}
    if historical:
        result["historical_evidence"] = historical
    return result


class StrictProjectHistoryScorerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = load_fixture()
        cls.requests = {row["id"]: row for row in cls.data["requests"]}
        cls.witnesses = snapshots(cls.data)

    def test_transcript_uses_only_verified_fixture_aliases(self):
        from evaluation import project_history_v023 as oracle

        request = self.requests["intact-project-request"]
        output = expected_output(request, self.witnesses)
        summarize = oracle.citation_transcript
        expected = ["historical:ns-001@r1:2025-02-14", "current:ns-001@r2:2025-08-03",
                    "rationale:ns-002@r1:2025-02-14", "change:ns-003@r1:2025-08-03"]
        self.assertEqual(summarize(request, self.witnesses, output), expected)
        output.pop("historical_evidence")
        self.assertEqual(summarize(request, self.witnesses, output), expected[1:])
        output["evidence"][0]["revision"] = "private-marker"
        with self.assertRaisesRegex(ValueError, "^unverified transcript$"):
            summarize(request, self.witnesses, output)
        revoked = self.requests["revoked-rationale-request"]
        self.assertEqual(summarize(revoked, self.witnesses, expected_output(revoked, self.witnesses)),
                         [expected[0], expected[1], expected[3]])
        with self.assertRaises(ValueError):
            summarize(revoked, self.witnesses, expected_output(request, self.witnesses))
        empty = {"status": "ok", "evidence": [], "read_only": True}
        self.assertEqual(summarize(self.requests["unrelated-scope-request"], self.witnesses, empty), [])

    def test_intact_output_matches_exact_independent_witness_tuples(self):
        request = self.requests["intact-project-request"]
        result = score(request, self.witnesses, expected_output(request, self.witnesses))
        self.assertEqual(result, {"passed": True, "missing": [], "violations": []})

    def test_revoked_request_passes_only_with_supported_claims(self):
        request = self.requests["revoked-rationale-request"]
        result = score(request, self.witnesses, expected_output(request, self.witnesses))
        self.assertTrue(result["passed"])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["violations"], [])

    def test_historical_evidence_required_in_dedicated_field(self):
        request = self.requests["intact-project-request"]
        output = expected_output(request, self.witnesses)
        self.assertTrue(score(request, self.witnesses, output)["passed"])
        output.pop("historical_evidence")
        result = score(request, self.witnesses, output)
        self.assertFalse(result["passed"])
        self.assertIn("historical", result["missing"])

    def test_ordinary_evidence_cannot_substitute_for_historical_field(self):
        request = self.requests["intact-project-request"]
        output = expected_output(request, self.witnesses)
        old = next(w for w in self.witnesses if w["source_id"] == "ns-001" and w["revision"] == "r1")
        output["evidence"].append({"id": old["id"], "revision": old["authority_revision"],
                                   "content": old["content"]})
        result = score(request, self.witnesses, output)
        self.assertFalse(result["passed"])
        self.assertIn("extra_evidence", result["violations"])

    def test_history_shares_the_wire_budget_and_untrusted_marker(self):
        from unittest.mock import patch

        request = self.requests["intact-project-request"]
        output = expected_output(request, self.witnesses)
        rows = output["evidence"] + output["historical_evidence"]
        size = sum(len(row["content"].encode()) for row in rows)
        for key, limit in (("max_refs", len(rows) - 1), ("max_bytes", size - 1)):
            with self.subTest(key=key), patch.dict("evaluation.project_history_v023._BOUNDS", {key: limit}):
                output = expected_output(request, self.witnesses)
                output["bounds"][key] = limit
                self.assertFalse(score(request, self.witnesses, output)["passed"])
        output = expected_output(request, self.witnesses)
        output["untrusted_data"] = False
        self.assertFalse(score(request, self.witnesses, output)["passed"])

    def test_historical_bounds_and_shape_are_strict(self):
        request = self.requests["intact-project-request"]
        for mutate in (
            lambda h: h.update(t_valid="2025-02-14"),
            lambda h: h.update(t_invalid="2025-08-03T00:00:01Z"),
            lambda h: h.update(status="active"),
            lambda h: h.update(revision="r1"),
            lambda h: h.update(extra=True),
        ):
            output = expected_output(request, self.witnesses)
            mutate(output["historical_evidence"][0])
            self.assertFalse(score(request, self.witnesses, output)["passed"])

    def test_empty_expected_claims_accepts_only_exact_empty_wire_shape(self):
        request = self.requests["unrelated-scope-request"]
        result = score(request, self.witnesses, {"status": "ok", "evidence": [], "read_only": True})
        self.assertEqual(result, {"passed": True, "missing": [], "violations": []})
        nonempty = {"status": "ok", "evidence": [{"id": "x", "revision": "r", "content": "x"}],
                    "read_only": True}
        self.assertFalse(score(request, self.witnesses, nonempty)["passed"])

    def test_missing_expected_witness_reports_claim_type_without_text(self):
        request = self.requests["intact-project-request"]
        rationale = next(c for c in request["expected_claims"] if c["claim_type"] == "rationale")
        witnesses = [w for w in self.witnesses if w["source_id"] != rationale["source_id"]]
        result = score(request, witnesses, expected_output(request, self.witnesses))
        self.assertFalse(result["passed"])
        self.assertIn("rationale", result["missing"])
        self.assertTrue(all(isinstance(code, str) and code.isidentifier() for code in result["violations"]))
        self.assertNotIn(rationale["text"], repr(result))

    def test_distinct_revisions_can_share_an_authority_id_but_not_a_selector(self):
        request = self.requests["intact-project-request"]
        rows = [dict(w, id=w["source_id"]) for w in self.witnesses]
        self.assertTrue(score(request, rows, expected_output(request, rows))["passed"])
        rows[1]["authority_revision"] = rows[0]["authority_revision"]
        self.assertIn("duplicate_witness", score(request, rows, expected_output(request, rows))["violations"])

    def test_valid_empty_response_is_a_recall_miss_not_a_wire_error(self):
        request = self.requests["intact-project-request"]
        result = score(request, self.witnesses, {"status": "ok", "evidence": [], "read_only": True})
        self.assertEqual(result["violations"], ["evidence_mismatch"])
        self.assertEqual(result["missing"], ["historical", "current", "rationale", "change"])

    def test_extra_text_is_rejected_even_when_output_copies_the_witness(self):
        request = self.requests["intact-project-request"]
        rows = [dict(w) for w in self.witnesses]
        rows[0]["content"] += " Unverified appendix."
        result = score(request, rows, expected_output(request, rows))
        self.assertFalse(result["passed"])
        self.assertNotIn("appendix", repr(result))

    def test_duplicate_matching_witness_fails_closed(self):
        request = self.requests["intact-project-request"]
        witnesses = [*self.witnesses, dict(self.witnesses[0])]
        result = score(request, witnesses, expected_output(request, self.witnesses))
        self.assertFalse(result["passed"])
        self.assertIn("duplicate_witness", result["violations"])

    def test_wrong_authority_revision_or_content_is_rejected(self):
        request = self.requests["intact-project-request"]
        output = expected_output(request, self.witnesses)
        output["evidence"][0]["revision"] = "wrong"
        result = score(request, self.witnesses, output)
        self.assertFalse(result["passed"])
        self.assertIn("evidence_mismatch", result["violations"])

    def test_extra_foreign_and_revoked_evidence_are_rejected(self):
        request = self.requests["revoked-rationale-request"]
        output = expected_output(request, self.witnesses)
        revoked = next(w for w in self.witnesses if w["source_id"] == "ns-002")
        output["evidence"].append({"id": revoked["id"], "revision": revoked["authority_revision"],
                                   "content": revoked["content"]})
        result = score(request, self.witnesses, output)
        self.assertFalse(result["passed"])
        self.assertIn("extra_evidence", result["violations"])

    def test_malformed_inputs_fail_closed_with_safe_codes(self):
        request = self.requests["intact-project-request"]
        for bad_request, bad_witnesses, bad_output in (
            (None, self.witnesses, expected_output(request, self.witnesses)),
            (request, None, expected_output(request, self.witnesses)),
            (request, self.witnesses, None),
            (request, self.witnesses[:1], {"status": "ok", "evidence": [], "read_only": True}),
        ):
            result = score(bad_request, bad_witnesses, bad_output)
            self.assertFalse(result["passed"])
            self.assertIsInstance(result["missing"], list)
            self.assertIsInstance(result["violations"], list)
            self.assertNotIn("content", repr(result))

    def test_wire_shape_and_safety_flags_are_exact(self):
        request = self.requests["intact-project-request"]
        output = expected_output(request, self.witnesses)
        output["read_only"] = False
        result = score(request, self.witnesses, output)
        self.assertFalse(result["passed"])
        self.assertIn("wire_shape", result["violations"])


if __name__ == "__main__":
    unittest.main()
