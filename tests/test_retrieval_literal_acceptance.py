"""Shared path/quote protections must hold in all three opt-in views."""
import unicodedata
import unittest

from tests import test_query_support


class RetrievalLiteralAcceptanceTests(unittest.TestCase):
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember
    routes = test_query_support.QuerySupportTests.routes

    def test_latin_normalization_does_not_rewrite_path_fragments_or_quoted_names(self):
        policy = {"language": "fr", "terms": ["café"]}
        for text in ("Cedar /srv/item:café backup", "Cedar ./item:café backup",
                     "Cedar ../item:café backup", "Cedar 「café」 backup",
                     "Cedar 『café』 backup", "Cedar «café» backup"):
            fact = self.remember(text)
            for route in self.routes():
                rows = route("Cedar cafe backup", normalization_policy=policy, limit=100)
                self.assertNotIn(fact["id"], [r["id"] for r in rows])
        good = self.remember("Cedar café backup")
        for route in self.routes():
            self.assertIn(good["id"], [r["id"] for r in route("Cedar cafe backup", normalization_policy=policy)])

    def test_canonical_kana_quotes_and_quoted_paths_are_byte_exact(self):
        term = "がぞう"
        nfd = unicodedata.normalize("NFD", term)
        policy = {"version": "multilingual-normalization-v2", "language": "ja", "terms": [term]}
        for left, right in (("「", "」"), ("『", "』"), ("«", "»")):
            bad = self.remember("Cedar " + term + " backup /srv/" + term)
            query = "Cedar " + nfd + " backup " + left + "/srv/" + nfd + right
            good = self.remember("Cedar " + nfd + " backup /srv/" + nfd)
            for route in self.routes():
                rows = route(query, normalization_policy=policy, limit=100)
                self.assertNotIn(bad["id"], [r["id"] for r in rows])
                self.assertIn(good["id"], [r["id"] for r in rows])

    def test_typo_fallback_cannot_rewrite_paths_or_multilingual_quoted_names(self):
        for text in ("Cedar /srv/item:backup", "Cedar ./item:backup", "Cedar ../item:backup",
                     "Cedar 「backup」", "Cedar 『backup』", "Cedar «backup»"):
            fact = self.remember(text)
            for route in self.routes():
                rows = route("Cedar bakcup", typo_policy={"terms": ["bakcup"]}, limit=100)
                self.assertNotIn(fact["id"], [r["id"] for r in rows])
        good = self.remember("Cedar backup")
        for route in self.routes():
            self.assertIn(good["id"], [r["id"] for r in route("Cedar bakcup", typo_policy={"terms": ["bakcup"]})])


if __name__ == "__main__":
    unittest.main()
