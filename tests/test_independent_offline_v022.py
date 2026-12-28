import unittest
from unittest.mock import patch

from evaluation.independent_offline_v022 import (
    REQUIRED_CLASSES,
    canonical_digest,
    current_bindings,
    score_fixture,
)
from evaluation.retrieval_acceptance_v022 import DEVELOPMENT_CASES, evaluate


class IndependentOfflineTests(unittest.TestCase):
    def fixture(self):
        cases, corpus = [], []
        for index, category in enumerate(sorted(REQUIRED_CLASSES)):
            positive = not category.startswith("negative_")
            ids = [f"ind-record-{index}-a", f"ind-record-{index}-b"] if category == "multi_hop" else ([f"ind-record-{index}-a"] if positive else [])
            corpus.extend({"id": record_id, "payload": f"Synthetic independent payload {record_id}", "eligible": True} for record_id in ids)
            if category == "negative_ineligible":
                corpus.append({"id": "ind-hidden", "payload": "Dragonfruit restricted code ZB192", "eligible": False})
            case_id = f"ind-case-{index}"
            cases.append({"id": case_id, "class": category, "answerable": positive, "expected_ids": ids,
                          "query": f"Independent synthetic query for {category}", "evidence": "Full synthetic evidence chain: " + ",".join(ids)})
        return {"cases": cases, "corpus": corpus}

    def manifest(self, fixture):
        return {"schema_version": "retrieval-holdout-manifest-v1", "dataset_id": "public-independent-fixture-v1",
                "dataset_sha256": canonical_digest(fixture), **current_bindings()}

    def test_negative_controls_and_evidence_checked_before_execution(self):
        for change in ('no_private', 'empty_positive', 'positive_negative'):
            f = self.fixture()
            if change == 'no_private':
                f['corpus'] = [r for r in f['corpus'] if r['eligible']]
            elif change == 'empty_positive':
                f['cases'][0]['expected_ids'] = []
            else:
                next(c for c in f['cases'] if not c['answerable'])['expected_ids'] = [f['corpus'][0]['id']]
            with self.subTest(change=change), patch('evaluation.independent_offline_v022._run_native') as runner:
                with self.assertRaises(ValueError):
                    score_fixture(f, self.manifest(f), authorized=True)
                runner.assert_not_called()

    def test_native_executes_complete_independent_suite(self):
        fixture = self.fixture()
        report = score_fixture(fixture, self.manifest(fixture), authorized=True)
        self.assertEqual(report["backend"], "native")
        from pathlib import Path
        from palimpsest.domains.cognition import cog_token
        if not Path(cog_token.default_model_dir()).exists():
            self.assertFalse(report["accepted"])
            self.assertEqual(report["unavailable_count"], 7)
            self.assertIsNone(report["evaluation"])
            return
        self.assertEqual(report["warm_evaluation"]["overall"]["case_count"], 7)
        self.assertEqual(report["evaluation"]["overall"]["case_count"], 7)
        self.assertEqual(report["evaluation"]["by_backend"].keys(), {"native"})

    def test_unavailable_native_fails_closed(self):
        fixture = self.fixture()
        with patch("evaluation.independent_offline_v022._run_native", return_value=([], [], ["ind-case-0"], {"status": "unavailable"})):
            report = score_fixture(fixture, self.manifest(fixture), authorized=True)
        self.assertFalse(report["accepted"])
        self.assertIsNone(report["evaluation"])
        self.assertNotIn("ind-case-0", repr(report))

    def test_requires_authorization_and_prebound_fixture_identity(self):
        fixture = self.fixture()
        manifest = self.manifest(fixture)
        with self.assertRaises(PermissionError):
            score_fixture(fixture, manifest)
        with self.assertRaises(ValueError):
            score_fixture(fixture, manifest | {"dataset_sha256": "e" * 64}, authorized=True)

    def test_rejects_development_ids_and_incomplete_classes(self):
        fixture = self.fixture()
        fixture["cases"][0]["id"] = DEVELOPMENT_CASES[0]["id"]
        with self.assertRaises(ValueError):
            score_fixture(fixture, self.manifest(fixture), authorized=True)
        fixture = self.fixture()
        fixture["cases"].pop()
        with self.assertRaises(ValueError):
            score_fixture(fixture, self.manifest(fixture), authorized=True)

    def test_rejects_ineligible_corpus_record_even_when_fixture_is_rebound(self):
        fixture = self.fixture()
        fixture["corpus"][0]["eligible"] = False
        with self.assertRaises(ValueError):
            score_fixture(fixture, self.manifest(fixture), authorized=True)

        fixture = self.fixture()
        with self.assertRaises(ValueError):
            score_fixture(fixture | {"rows": []}, self.manifest(fixture), authorized=True)

    def test_wrong_candidate_binding_rejected_before_backend(self):
        fixture = self.fixture()
        manifest = self.manifest(fixture) | {"candidate_sha256": "d" * 64}
        with patch("evaluation.independent_offline_v022._run_native") as run_native:
            with self.assertRaises(ValueError):
                score_fixture(fixture, manifest, authorized=True)
        run_native.assert_not_called()

    def test_rejects_ineligible_expected_evidence(self):
        fixture = self.fixture()
        hidden = next(row["id"] for row in fixture["corpus"] if not row["eligible"])
        fixture["cases"][-1]["expected_ids"] = [hidden]
        fixture["cases"][-1]["answerable"] = True
        with self.assertRaises(ValueError):
            score_fixture(fixture, self.manifest(fixture), authorized=True)

    def test_cli_requires_authorization_before_reading_inputs(self):
        from evaluation.independent_offline_v022 import main

        with self.assertRaises(PermissionError):
            main(["/no/such/fixture.json", "/no/such/manifest.json"])

    def test_evaluate_has_no_public_independent_switch(self):
        with self.assertRaises(TypeError):
            evaluate(DEVELOPMENT_CASES, [], independent=True)


if __name__ == "__main__":
    unittest.main()
