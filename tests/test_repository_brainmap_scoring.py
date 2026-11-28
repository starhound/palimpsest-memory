"""The automated brain-map rubric is structural only; correctness needs source review."""

import functools
import subprocess
import unittest
from pathlib import Path

from evaluation.repository_brainmap_scoring import (
    build_review_packet,
    evaluate_response,
)
from evaluation.repository_brainmap_study import SOURCE_REVISION, load_tasks

ROOT = Path(__file__).resolve().parents[1]
# The rubric pins its citations to a historical repository revision that lives
# in upstream ancestry absent from a public source-only snapshot. Skip the
# pinned-source assertions explicitly rather than erroring in git.
PINNED_SOURCE_UNAVAILABLE = (
    "pinned repository source revision %s is not present in this source-only "
    "snapshot" % SOURCE_REVISION
)


def requires_pinned_source(test):
    @functools.wraps(test)
    def guard(self, *args, **kwargs):
        try:
            probe = subprocess.run(
                ["git", "-C", str(ROOT), "cat-file", "-e",
                 SOURCE_REVISION + "^{commit}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        except OSError:
            probe = None
        if probe is None or probe.returncode != 0:
            self.skipTest(PINNED_SOURCE_UNAVAILABLE)
        return test(self, *args, **kwargs)
    return guard


class RepositoryBrainMapScoringTests(unittest.TestCase):
    def setUp(self):
        self.cases = {case["id"]: case for case in load_tasks()["cases"]}

    def payload(self, task_id, *, answer=None, implementation_line=None, test_line=None):
        case = self.cases[task_id]
        implementation_line = implementation_line or {
            "invalid-turn-role": 53,
            "duplicate-corpus-keys": 61,
            "nonfinite-usage": 120,
            "integral-usage": 120,
            "positive-timeout": 143,
            "preserve-config": 172,
            "completion-report": 219,
            "concurrent-report": 18,
            "usage-symlink-race": 200,
            "corpus-preflight": 68,
            "budget-abstention": 280,
            "remote-search-envelope": 89,
        }[task_id]
        test_line = test_line or {
            "invalid-turn-role": 472,
            "duplicate-corpus-keys": 15,
            "nonfinite-usage": 494,
            "integral-usage": 501,
            "positive-timeout": 507,
            "preserve-config": 520,
            "completion-report": 535,
            "concurrent-report": 546,
            "usage-symlink-race": 563,
            "corpus-preflight": 484,
            "budget-abstention": 53,
            "remote-search-envelope": 60,
        }[task_id]
        answer = answer or " ".join([case["symbol"], *case["contract_terms"]])
        return {
            "answer": answer,
            "citations": [
                f'{case["target"]}:{implementation_line}',
                f'{case["test_file"]}:{test_line}',
            ],
        }

    @requires_pinned_source
    def test_each_frozen_task_has_in_scope_citations_and_never_auto_scores_truth(self):
        for task_id in self.cases:
            with self.subTest(task_id=task_id):
                result = evaluate_response(task_id, self.payload(task_id))
                self.assertEqual(result["structural_proxy_status"], "pass")
                self.assertIsNone(result["automated_factual_correctness"])
                self.assertEqual(result["reviewed_correctness"], {"status": "pending", "value": None})
                self.assertEqual(result["unsupported_claims"], {"status": "pending", "value": None})

    @requires_pinned_source
    def test_wrong_path_is_rejected_even_when_path_is_in_fixture_allowlist(self):
        value = self.payload("invalid-turn-role")
        value["citations"][0] = "palimpsest/client.py:89"
        result = evaluate_response("invalid-turn-role", value)
        self.assertEqual(result["structural_proxy_status"], "fail")
        self.assertEqual(result["citations"][0]["reason"], "wrong task path")
        self.assertIsNone(result["automated_factual_correctness"])

    @requires_pinned_source
    def test_out_of_bounds_line_is_rejected_against_pinned_git_object(self):
        value = self.payload("invalid-turn-role")
        value["citations"][0] = "evaluation/replay_harness.py:99999"
        result = evaluate_response("invalid-turn-role", value)
        self.assertEqual(result["structural_proxy_status"], "fail")
        self.assertEqual(result["citations"][0]["reason"], "line outside pinned file")

    @requires_pinned_source
    def test_irrelevant_lines_in_correct_files_are_rejected_by_frozen_anchor_proxy(self):
        value = self.payload("invalid-turn-role", implementation_line=1, test_line=1)
        result = evaluate_response("invalid-turn-role", value)
        self.assertEqual(result["structural_proxy_status"], "fail")
        self.assertFalse(result["checks"]["task_relevant_line_coverage"])
        self.assertTrue(all(item["valid"] for item in result["citations"]))
        self.assertTrue(all(not item["task_relevant_line_proxy"] for item in result["citations"]))

    @requires_pinned_source
    def test_missing_expected_symbol_and_contract_terms_fail_only_proxy(self):
        value = self.payload("invalid-turn-role", answer="I do not know the answer.")
        result = evaluate_response("invalid-turn-role", value)
        self.assertEqual(result["structural_proxy_status"], "fail")
        self.assertFalse(result["checks"]["expected_symbol_present"])
        self.assertTrue(all(not present for present in result["checks"]["contract_term_coverage"].values()))
        self.assertIsNone(result["automated_factual_correctness"])

    @requires_pinned_source
    def test_correct_terms_and_relevant_citations_do_not_establish_truth(self):
        value = self.payload(
            "invalid-turn-role",
            answer="validate_episode accepts every role and coerces non-text values. "
            "ValueError role text",
        )
        result = evaluate_response("invalid-turn-role", value)
        self.assertEqual(result["structural_proxy_status"], "pass")
        self.assertIsNone(result["automated_factual_correctness"])
        self.assertEqual(result["reviewed_correctness"]["status"], "pending")

    def test_duplicate_json_keys_are_not_silently_accepted(self):
        response = '{"answer":"validate_episode ValueError role text",' \
            '"answer":"wrong",' \
            '"citations":["evaluation/replay_harness.py:53",' \
            '"evaluation/test_replay_harness.py:472"]}'
        result = evaluate_response("invalid-turn-role", response)
        self.assertEqual(result["structural_proxy_status"], "fail")
        self.assertFalse(result["checks"]["json_valid"])

    @requires_pinned_source
    def test_citation_list_is_bounded_for_review_packet_materialization(self):
        value = self.payload("invalid-turn-role")
        value["citations"] = value["citations"] * 7
        result = evaluate_response("invalid-turn-role", value)
        self.assertFalse(result["checks"]["citation_count_within_limit"])
        packet = build_review_packet("invalid-turn-role", value)
        self.assertEqual(len(packet["citations_and_pinned_source_lines"]), 12)
        self.assertTrue(packet["citation_count_exceeded"])

    @requires_pinned_source
    def test_blind_review_packet_omits_arm_time_and_keeps_source_review_pending(self):
        value = self.payload("invalid-turn-role") | {"arm": "brainmap", "elapsed_ms": 1234}
        packet = build_review_packet("invalid-turn-role", value)
        self.assertNotIn("arm", packet)
        self.assertNotIn("elapsed_ms", packet)
        self.assertRegex(packet["blind_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(len(packet["citations_and_pinned_source_lines"]), 2)
        self.assertTrue(all("source_context" in row for row in packet["citations_and_pinned_source_lines"]))
        self.assertEqual(packet["reviewed_correctness"]["status"], "pending")
        self.assertEqual(packet["unsupported_claims"]["status"], "pending")
        self.assertNotIn("structural_proxy_status", packet)


if __name__ == "__main__":
    unittest.main()
