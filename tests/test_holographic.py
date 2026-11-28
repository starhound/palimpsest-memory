"""Contract tests and a deterministic, synthetic retrieval comparison."""
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


class HolographicTests(unittest.TestCase):
    def module(self):
        self.assertIsNotNone(importlib.util.find_spec("palimpsest.holographic"),
                             "experimental BSC implementation is missing")
        return importlib.import_module("palimpsest.holographic")

    def test_primitives(self):
        h = self.module()
        a, b = h.atomic("alpha"), h.atomic("beta")
        self.assertEqual(h.bind(h.bind(a, b), b), a)
        self.assertEqual(h.bind(a, a), 0)
        self.assertEqual(h.similarity(a, a), 1.0)
        self.assertEqual(h.similarity(a, a ^ ((1 << 8192) - 1)), -1.0)
        self.assertLess(abs(h.similarity(a, b)), 0.06)
        self.assertEqual(a, h.atomic("alpha"))
        self.assertGreater(a.bit_length(), 8000)
        for dim in (256, 257, 8192):
            self.assertLess(h.atomic("alpha", dim), 1 << dim)
        for dim in (0, 255, -1, True, 256.0):
            with self.assertRaises((ValueError, TypeError)):
                h.atomic("alpha", dim)
        with self.assertRaises(ValueError):
            h.similarity(-1, a)
        with self.assertRaises(ValueError):
            h.similarity(1 << 8192, a)

    def test_bundle_majority_and_noisy_cue(self):
        h = self.module()
        self.assertTrue(callable(getattr(h, "bundle", None)), "missing majority bundle")
        a, b, c = (h.atomic(s) for s in ("alpha", "beta", "gamma"))
        self.assertEqual(h.bundle([a]), a)
        self.assertEqual(h.bundle([a, a, b]), a)
        majority = h.bundle([a, b, c])
        self.assertEqual(majority, (a & b) | (a & c) | (b & c))
        self.assertGreater(h.similarity(a, majority), 0.40)
        pair = h.bundle([a, b])
        self.assertEqual(pair, h.bundle([b, a]))
        self.assertEqual(pair & ~(a ^ b), a & b)
        self.assertGreater(h.similarity(a, pair), 0.40)
        self.assertGreater(h.similarity(b, pair), 0.40)
        for count in range(1, 10):
            vecs = [h.atomic(str(i), 257) for i in range(count)]
            actual = h.bundle(iter(vecs), 257)
            for bit in range(257):
                votes = sum((v >> bit) & 1 for v in vecs)
                if votes * 2 != count:
                    self.assertEqual((actual >> bit) & 1, int(votes * 2 > count))
        with self.assertRaises(ValueError):
            h.bundle([])
        with self.assertRaises(ValueError):
            h.bundle([1 << 8192])

    def test_encode_text_normalized_and_trigrams(self):
        h = self.module()
        self.assertTrue(callable(getattr(h, "encode_text", None)), "missing encode_text")
        # Text encoding should be case-insensitive, normalized words + char trigrams
        t1 = h.encode_text("The quick brown fox.")
        t2 = h.encode_text("the QUICK brown FOX!!!")
        self.assertEqual(t1, t2)

        # Exact match should give 1.0 (deterministic bundling)
        self.assertEqual(h.similarity(t1, t2), 1.0)

        # Slight modification should have strong partial similarity
        t3 = h.encode_text("The quick brown cat.")
        self.assertGreater(h.similarity(t1, t3), 0.50)
        self.assertLess(h.similarity(t1, t3), 0.99)

        # Dissimilar text should have near 0 similarity
        t4 = h.encode_text("An entirely independent sentence about something else.")
        self.assertLess(abs(h.similarity(t1, t4)), 0.08)

        # Test empty input handling
        with self.assertRaises(ValueError):
            h.encode_text("")
        with self.assertRaises(ValueError):
            h.encode_text("   ,,,  !!! ")

    def test_holographic_index_class(self):
        h = self.module()
        self.assertTrue(hasattr(h, "HolographicIndex"), "missing HolographicIndex class")
        index = h.HolographicIndex(dimensions=8192)

        # Test encode and score methods
        enc = index.encode("The quick brown fox.")
        self.assertEqual(enc, h.encode_text("The quick brown fox.", 8192))

        score = index.score("fox", "The quick brown fox.")
        # Self-consistency check on scoring via underlying similarity
        self.assertAlmostEqual(score, h.similarity(h.encode_text("fox", 8192), enc, 8192))

        # Experimental key bound records: associate(subject, relation, value)
        # S - R - V binding: bundle of [ S * R * V ] or similar?
        # The prompt says: "associate(subject,relation,value) experimental key bound records and
        # recall(subject,relation,candidates) rank unbinding similarity"
        # Since it is an unbinding rank, if we associate (s, r, v), we should be able to recall
        # which candidate c is closest to v given (s, r) by unbinding or comparing similarity.
        # Classic BSC role binding: record = bind(bind(atomic(s), atomic(r)), atomic(v))
        # Wait, if record = bind(bind(s, r), v), then bind(record, bind(s, r)) = v!
        # Because bind is XOR! bind(a, b) = a ^ b, so:
        # record ^ s ^ r = v
        # Let's verify if that holds.
        index.associate("sky", "color", "blue")
        index.associate("fire", "color", "red")

        # Test recall: returns candidates sorted by similarity score (descending)
        # as list of tuples (candidate, score)
        ranking = index.recall("sky", "color", ["red", "blue", "green"])
        self.assertEqual(ranking[0][0], "blue")
        self.assertGreater(ranking[0][1], 0.20)
        self.assertLess(ranking[1][1], 0.08)
        self.assertLess(ranking[2][1], 0.08)

        # Empty candidates or invalid inputs
        with self.assertRaises(ValueError):
            index.recall("sky", "color", [])

    def test_mechanism_limitations_and_false_match_rate(self):
        h = self.module()
        # Compare false positive rate to chance over synthetic distractors
        # For 8192d, expect average similarity around 0 (SD ~ 1 / 90) for randoms
        import random
        random.seed(13)
        d = 8192
        trials = 128
        matching = 0
        for i in range(trials):
            a = h.atomic(f"s{i}", d)
            b = h.atomic(f"t{i}", d)
            score = h.similarity(a, b, d)
            if abs(score) > 0.15:
                matching += 1
        # <10% should have even moderate match for unrelated
        self.assertLess(matching, 0.10 * trials)
        # Own vector never matches unrelated by accident
        a = h.atomic("a", d)
        unrelateds = [h.atomic(f"zzz_{i}", d) for i in range(50)]
        sims = [h.similarity(a, z, d) for z in unrelateds]
        self.assertLess(max(abs(s) for s in sims), 0.12)  # All near zero, always <0.12
