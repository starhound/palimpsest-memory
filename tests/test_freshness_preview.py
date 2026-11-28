"""Offline configuration diagnostics preserve historical freshness selection."""

import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from palimpsest import cli
from palimpsest.freshness import FreshnessPolicy


class FreshnessPreviewTests(unittest.TestCase):
    def policy(self, rules):
        return FreshnessPolicy({"version": "review-fixture-v1", "rules": rules})

    def test_identical_selectors_include_defaults_and_first_declaration_wins(self):
        policy = self.policy(
            [
                {"review_after_days": 10},
                {"category": "*", "source_type": "*", "suppress_after_days": 1},
            ]
        )
        preview = policy.preview()
        self.assertEqual(preview["policy_version"], "review-fixture-v1")
        self.assertEqual(preview["tie_semantics"], "first-declared-most-specific")
        self.assertEqual(preview["rule_index_base"], 0)
        self.assertEqual(
            preview["diagnostics"],
            [
                {
                    "kind": "identical_selectors",
                    "rule_indexes": [0, 1],
                    "preferred_rule_index": 0,
                    "shadowed_rule_index": 1,
                }
            ],
        )
        self.assertTrue(preview["complete"])
        result = policy.assess(
            {"created_at": "2026-01-01T00:00:00Z"}, as_of="2026-01-12T00:00:00Z"
        )
        self.assertEqual(result["freshness_status"], "review")
        self.assertFalse(result["freshness_suppressed"])

    def test_cross_axis_wildcards_report_equal_specificity_overlap(self):
        policy = self.policy(
            [
                {"category": "operational", "review_after_days": 10},
                {"source_type": "user", "suppress_after_days": 1},
            ]
        )
        self.assertEqual(
            policy.preview()["diagnostics"],
            [
                {
                    "kind": "equal_specificity_overlap",
                    "rule_indexes": [0, 1],
                    "preferred_rule_index": 0,
                }
            ],
        )
        result = policy.assess(
            {
                "category": "operational",
                "source": "user:fixture",
                "created_at": "2026-01-01T00:00:00Z",
            },
            as_of="2026-01-12T00:00:00Z",
        )
        self.assertEqual(result["freshness_status"], "review")
        reversed_policy = self.policy(
            list(
                reversed(
                    [
                        {"category": "operational", "review_after_days": 10},
                        {"source_type": "user", "suppress_after_days": 1},
                    ]
                )
            )
        )
        self.assertEqual(
            reversed_policy.assess(
                {
                    "category": "operational",
                    "source": "user:fixture",
                    "created_at": "2026-01-01T00:00:00Z",
                },
                as_of="2026-01-12T00:00:00Z",
            )["freshness_status"],
            "suppressed",
        )

    def test_disjoint_case_sensitive_and_unequal_specificity_rules_are_not_ambiguous(
        self,
    ):
        policy = self.policy(
            [
                {"category": "operational", "review_after_days": 1},
                {"category": "Operational", "review_after_days": 2},
                {"category": "preference", "review_after_days": 3},
                {
                    "category": "operational",
                    "source_type": "user",
                    "review_after_days": 20,
                },
                {
                    "category": "operational",
                    "source_type": "hms-import",
                    "review_after_days": 30,
                },
            ]
        )
        self.assertEqual(policy.preview()["diagnostics"], [])
        self.assertEqual(
            policy.assess(
                {
                    "category": "operational",
                    "source": "user:fixture",
                    "created_at": "2026-01-01T00:00:00Z",
                },
                as_of="2026-01-12T00:00:00Z",
            )["freshness_status"],
            "current",
        )

    def test_preview_is_deterministic_and_does_not_mutate_configuration_or_assessment(
        self,
    ):
        config = {
            "version": "historical-v1",
            "rules": [
                {"category": "operational", "review_after_days": 10},
                {"source_type": "user", "suppress_after_days": 1},
                {
                    "category": "operational",
                    "source_type": "user",
                    "review_after_days": 30,
                },
            ],
        }
        original = copy.deepcopy(config)
        policy = FreshnessPolicy(config)
        rules = copy.deepcopy(policy.rules)
        record = {
            "category": "operational",
            "source": "user:fixture",
            "created_at": "2026-01-01T00:00:00Z",
        }
        before = policy.assess(record, as_of="2026-01-12T00:00:00Z")
        result = policy.preview()
        self.assertEqual(result, policy.preview())
        self.assertEqual(before, policy.assess(record, as_of="2026-01-12T00:00:00Z"))
        self.assertEqual(config, original)
        self.assertEqual(policy.rules, rules)
        # Pairwise overlap does not claim either rule wins over a more specific rule.
        self.assertEqual(before["freshness_status"], "current")
        result["diagnostics"][0]["rule_indexes"].append(999)
        self.assertEqual(policy.preview()["diagnostics"][0]["rule_indexes"], [0, 1])

    def test_disabled_policy_has_complete_empty_preview(self):
        result = FreshnessPolicy().preview()
        self.assertEqual(result["policy_version"], FreshnessPolicy.DEFAULT_VERSION)
        self.assertEqual(result["rule_count"], 0)
        self.assertEqual(result["diagnostics"], [])
        self.assertTrue(result["complete"])

    def test_large_disjoint_policy_reports_comparison_truncation(self):
        result = self.policy(
            [{"category": str(i), "review_after_days": 1} for i in range(142)]
        ).preview()
        self.assertFalse(result["complete"])
        self.assertEqual(result["checked_pairs"], 10000)
        self.assertEqual(result["total_pairs"], 10011)
        self.assertEqual(result["diagnostics"], [])

    def test_many_duplicates_bound_diagnostics_and_keep_stable_indexes(self):
        policy = self.policy([{"review_after_days": 1} for _ in range(16)])
        result = policy.preview()
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["diagnostics"]), 100)
        self.assertEqual(result["diagnostics"][0]["rule_indexes"], [0, 1])
        self.assertEqual(result, policy.preview())

    def test_cli_previews_explicit_json_without_database_or_service(self):
        config = {
            "version": "offline-v1",
            "rules": [
                {"review_after_days": 1},
                {"review_after_days": 2},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "absent" / "memory.sqlite3"
            output = io.StringIO()
            with (
                patch.object(
                    cli, "Store", side_effect=AssertionError("database accessed")
                ),
                patch.object(
                    cli, "Service", side_effect=AssertionError("service constructed")
                ),
                patch(
                    "sys.argv",
                    [
                        "palimpsest",
                        "--db",
                        str(database),
                        "freshness-policy-preview",
                        "--policy",
                        json.dumps(config),
                    ],
                ),
                redirect_stdout(output),
            ):
                cli.main()
            self.assertEqual(
                json.loads(output.getvalue()), FreshnessPolicy(config).preview()
            )
            self.assertFalse(database.parent.exists())

    def test_cli_rejects_invalid_config_without_database_or_service(self):
        with (
            patch.object(cli, "Store", side_effect=AssertionError("database accessed")),
            patch.object(
                cli, "Service", side_effect=AssertionError("service constructed")
            ),
            patch(
                "sys.argv",
                [
                    "palimpsest",
                    "freshness-policy-preview",
                    "--policy",
                    '{"version":"invalid","rules":[{"review_after_days":-1}]}',
                ],
            ),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
        ):
            with self.assertRaises(SystemExit) as caught:
                cli.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("finite non-negative number", errors.getvalue())
