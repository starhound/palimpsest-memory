"""Repeated votes survive while identical deterministic atoms are shared."""

import unittest
from unittest.mock import patch

from palimpsest import holographic


class TextAtomReuseTests(unittest.TestCase):
    def test_each_distinct_symbol_is_expanded_once_but_votes_are_preserved(self):
        text = "Cedar backup Cedar backup Cedar backup"
        original = holographic.atomic
        with patch.object(holographic, "atomic", wraps=original) as atom:
            actual = holographic.encode_text(text)
        symbols = [call.args[0] for call in atom.call_args_list]
        self.assertGreater(len(symbols), 2)
        self.assertEqual(
            len(symbols), len(set(symbols)), "duplicate BSC atoms were re-expanded"
        )
        self.assertEqual(
            actual, holographic.bundle([original(s) for s in self.symbols(text)])
        )

    @staticmethod
    def symbols(text):
        normalized = "".join(
            c if c.isalnum() or c.isspace() else " " for c in text.lower()
        )
        words = normalized.split()
        joined = " " + " ".join(words) + " "
        return ["word:" + w for w in words] + [
            "trigram:" + joined[i : i + 3] for i in range(len(joined) - 2)
        ]

    def test_exact_vectors_for_repetition_unicode_order_negation_and_odd_dimensions(
        self,
    ):
        for text in (
            "a",
            "Cedar cedar CEDAR!",
            "Cedar backup " * 40,
            "Café café 東京 東京",
            "alpha owns beta",
            "beta owns alpha",
            "alpha does not own beta",
            "alpha owns beta now",
        ):
            for dimensions in (257, 8192):
                with self.subTest(text=text[:30], dimensions=dimensions):
                    expected = holographic.bundle(
                        [holographic.atomic(s, dimensions) for s in self.symbols(text)],
                        dimensions,
                    )
                    self.assertEqual(
                        holographic.encode_text(text, dimensions), expected
                    )

    def test_reuse_does_not_escape_one_encode_call(self):
        with patch.object(holographic, "atomic", wraps=holographic.atomic) as atom:
            holographic.encode_text("Cedar Cedar")
            first = atom.call_count
            holographic.encode_text("Cedar Cedar")
        self.assertGreater(first, 0)
        self.assertEqual(atom.call_count, first * 2)

    def test_empty_and_wrong_type_refusals_are_unchanged(self):
        for value in ("", "!!!", "   "):
            with self.assertRaises(ValueError):
                holographic.encode_text(value)
        for value in (None, 1, b"cedar"):
            with self.assertRaises(TypeError):
                holographic.encode_text(value)
