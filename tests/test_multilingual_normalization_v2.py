"""Issue 27 acceptance: canonical Unicode equivalence through real FTS routes."""
import unicodedata
import unittest
from unittest.mock import patch

from palimpsest.multilingual_normalization import validate_policy
from tests import test_query_support

VERSION = "multilingual-normalization-v2"


def policy(language, *terms):
    return {"version": VERSION, "language": language, "terms": list(terms)}


class CanonicalNormalizationTests(unittest.TestCase):
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember
    routes = test_query_support.QuerySupportTests.routes

    def test_canonical_scripts_both_directions_and_single_term_candidates(self):
        for language, term in (("el", "καφές"), ("ru", "настройка"),
                               ("ko", "설정"), ("ja", "がぞう")):
            nfd = unicodedata.normalize("NFD", term)
            self.assertNotEqual(term, nfd)
            for source_word, query_word in ((term, nfd), (nfd, term)):
                fact = self.remember(source_word)
                for route in self.routes():
                    with self.subTest(language=language, query=query_word):
                        rows = route(query_word, normalization_policy=policy(language, term), limit=100)
                        row = next(r for r in rows if r["id"] == fact["id"])
                        self.assertEqual(row["content"], source_word)
                        self.assertEqual(row["normalization"]["version"], VERSION)
                        self.assertEqual(row["citation"]["revision_id"], fact["id"])

    def test_mixed_scripts_accents_source_and_exact_priority(self):
        for language, term in (("el", "καφές"), ("ru", "настройка"),
                               ("ko", "설정"), ("ja", "がぞう")):
            nfd = unicodedata.normalize("NFD", term)
            source = "test:/srv/José_東京/ID-123 — Καφές"
            exact_text = "東京 Москва José " + nfd + " backup"
            exact = self.remember(exact_text, source)
            self.remember("東京 Москва José " + term + " backup " + term * 3)
            with self.store._connection() as db:
                before = list(db.iterdump())
            for route in self.routes():
                rows = route(exact_text, normalization_policy=policy(language, term), limit=1)
                self.assertEqual([r["id"] for r in rows], [exact["id"]])
                self.assertTrue(rows[0]["normalization"]["exact_support"])
                self.assertEqual(rows[0]["content"], exact_text)
                self.assertEqual(rows[0]["source"], source)
            with self.store._connection() as db:
                self.assertEqual(before, list(db.iterdump()))

    def test_no_accent_deletion_translation_transliteration_or_confusables(self):
        for language, term, wrong in (("el", "καφές", "καφες"),
                                       ("el", "καφές", "καφέσ"),
                                       ("el", "καφές", "Καφές"),
                                       ("ru", "настройка", "настроика"),
                                       ("ru", "настройка", "nastroika"),
                                       ("ru", "настройка", "нaстройка"),
                                       ("ko", "설정", "configuration"),
                                       ("ja", "がぞう", "かぞう"),
                                       ("ja", "がぞう", "ガゾウ")):
            fact = self.remember("Cedar " + wrong + " backup")
            for route in self.routes():
                rows = route("Cedar " + term + " backup", normalization_policy=policy(language, term))
                self.assertNotIn(fact["id"], [r["id"] for r in rows])

    def test_quotes_entities_ids_and_paths_do_not_gain_canonical_equivalence(self):
        term = "καφές"
        nfd = unicodedata.normalize("NFD", term)
        for query, wrong, entities in (
                ('Cedar "' + nfd + '" backup', "Cedar " + term + " backup", None),
                ("Cedar " + nfd + " backup", 'Cedar "' + term + '" backup', None),
                ("Cedar " + nfd + " backup", "Cedar " + term + " backup", [term]),
                ("Cedar " + nfd + " backup /srv/" + nfd, "Cedar " + term + " backup /srv/" + term, None),
                ("Cedar " + nfd + " backup ID-123", "Cedar " + term + " backup ID-124", None),
                ("Cedar " + nfd + " backup José", "Cedar " + term + " backup Jose", None)):
            fact = self.remember(wrong, entities=entities)
            for route in self.routes():
                rows = route(query, normalization_policy=policy("el", term), limit=100)
                self.assertNotIn(fact["id"], [r["id"] for r in rows])
        quoted = self.remember('Cedar "' + nfd + '" backup')
        for route in self.routes():
            rows = route('Cedar "' + nfd + '" backup', normalization_policy=policy("el", term), limit=100)
            self.assertIn(quoted["id"], [r["id"] for r in rows])

    def test_unselected_script_tokens_remain_byte_exact(self):
        greek = "καφές"
        cyrillic = "настройка"
        fact = self.remember("東京 " + unicodedata.normalize("NFD", greek) + " " +
                             unicodedata.normalize("NFD", cyrillic) + " backup")
        for route in self.routes():
            self.assertNotIn(fact["id"], [r["id"] for r in route(
                "東京 " + greek + " " + cyrillic + " backup",
                normalization_policy=policy("el", greek))])
            self.assertIn(fact["id"], [r["id"] for r in route(
                "東京 " + greek + " " + unicodedata.normalize("NFD", cyrillic) + " backup",
                normalization_policy=policy("el", greek))])

    def test_scope_and_missing_predicate_controls_on_new_policy(self):
        text = "東京 " + unicodedata.normalize("NFD", "настройка") + " backup"
        good = self.remember(text)
        for field, value in (("namespace", "other"), ("workspace", "other"),
                             ("category", "query_negative"), ("provenance_complete", 0),
                             ("t_valid", "2999-01-01T00:00:00Z")):
            bad = self.remember(text + " HIDDEN_SENTINEL")
            with self.store._connection(write=True) as db:
                db.execute(f"UPDATE memories SET {field}=? WHERE id=?", (value, bad["id"]))
        self.remember(text + " PRIVATE_SENTINEL", visibility="private", owner_agent="other", owner_deployment="other")
        for route in self.routes():
            rows = route("東京 настройка backup", normalization_policy=policy("ru", "настройка"))
            self.assertEqual([r["id"] for r in rows], [good["id"]])
            self.assertEqual(route("東京 настройка backup encryption key",
                                   normalization_policy=policy("ru", "настройка")), [])

    def test_explicit_version_language_and_bounded_selected_lexical_terms(self):
        for language, terms in (("el", ["Καφές"]), ("el", ["кафе"]),
                                ("ru", ["нaстройка"]), ("ru", ["ID-123"]),
                                ("ja", ["がぞう/画像"]), ("ko", ["설정_1"]),
                                ("ru", ["я" * 49]), ("el", ["καφε\u0301ς"]),
                                ("el", ["καφές", "καφές"]), ("zh", ["配置"])):
            with self.subTest(language=language, terms=terms), self.assertRaises(ValueError):
                validate_policy(policy(language, *terms), "query", 10)
        for version in (None, "multilingual-normalization-v1", "multilingual-normalization-v3"):
            value = {"language": "ru", "terms": ["настройка"]}
            if version:
                value["version"] = version
            with self.assertRaises(ValueError):
                validate_policy(value, "query", 10)
        self.assertEqual(validate_policy(policy("ru", "настройка"), "query", 10)["version"], VERSION)

    def test_original_negative_gate_labels_hash_and_recall_unchanged(self):
        from palimpsest.negative_query_evaluation import run_negative_query_evaluation
        from palimpsest.store import Store
        search, hybrid = Store.search, Store.search_hybrid

        def enabled(method):
            def call(store, query, *args, **kwargs):
                kwargs.setdefault("normalization_policy", policy("ru", "настройка"))
                return method(store, query, *args, **kwargs)
            return call

        with patch.object(Store, "search", enabled(search)), patch.object(Store, "search_hybrid", enabled(hybrid)):
            report = run_negative_query_evaluation()
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["dataset_sha256"], "4d1ce5a373c6963dffeefae5b7c9473a90c2ca65c7ce57023048f8decb7ff20f")
        for result in report["interfaces"].values():
            self.assertEqual(result["negative_metrics"]["false_positives"], 0)
            self.assertEqual(result["negative_metrics"]["queries"], 36)
            self.assertEqual(result["control_metrics"]["recalled"], 8)

    def test_python_text_work_refusal_and_snapshot_recovery(self):
        self.remember("東京 настрои\u0306ка backup")
        value = policy("ru", "настройка")
        with patch("palimpsest.multilingual_normalization.MAX_PYTHON_WORK", 1):
            for route in self.routes():
                with self.assertRaisesRegex(ValueError, "normalization search exceeded Python work budget"):
                    route("東京 настройка backup", normalization_policy=value)
        with self.store.transaction():
            for route in self.routes():
                self.assertTrue(route("東京 настройка backup", normalization_policy=value))
        self.remember("Москва настрои\u0306ка backup " + "x" * 16400)
        for route in self.routes():
            with self.assertRaisesRegex(ValueError, "normalization evidence exceeds 16384 characters"):
                route("Москва настройка backup", normalization_policy=value)


if __name__ == "__main__":
    unittest.main()
