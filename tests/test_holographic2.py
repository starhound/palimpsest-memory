"""Permutation, sequence encoding, and FWHT clean-up tests for holographic.py."""
import importlib
import importlib.util
import random
import unittest


class ModuleMixin:
    def module(self):
        self.assertIsNotNone(importlib.util.find_spec("palimpsest.holographic"),
                             "experimental BSC implementation is missing")
        return importlib.import_module("palimpsest.holographic")


class PermutationTests(ModuleMixin, unittest.TestCase):
    def test_rotation_roundtrip_and_wraparound(self):
        h = self.module()
        d = 256
        v = (1 << 0) | (1 << 1) | (1 << 3)
        # bit j moves to bit (j + n) mod d
        self.assertEqual(h.permute(v, 1, d), (1 << 1) | (1 << 2) | (1 << 4))
        # wraparound across the top of the register
        self.assertEqual(h.permute(1 << (d - 1), 1, d), 1)
        self.assertEqual(h.unpermute(1, 1, d), 1 << (d - 1))
        # inverse property holds for every rotation count, including n >= d
        for n in (0, 1, 2, 7, 100, d - 1, d, d + 5):
            self.assertEqual(h.unpermute(h.permute(v, n, d), n, d), v,
                             f"roundtrip failed for n={n}")
        self.assertEqual(h.permute(v, d, d), v)
        self.assertEqual(h.permute(v, 0, d), v)

    def test_rotation_near_orthogonality(self):
        h = self.module()
        d = 8192
        v = h.atomic("permute-orthogonality-probe", d)
        for n in range(1, 6):
            rotated = h.permute(v, n, d)
            self.assertLess(abs(h.similarity(rotated, v, d)), 0.06,
                            f"permute(v, {n}) should be near-orthogonal to v")

    def test_rotation_validation(self):
        h = self.module()
        v = h.atomic("permute-validate")
        with self.assertRaises(ValueError):
            h.permute(v, -1)
        with self.assertRaises(ValueError):
            h.permute(1 << 8192, 1)
        with self.assertRaises((ValueError, TypeError)):
            h.permute("not-a-vector", 1)


class SequenceEncodingTests(ModuleMixin, unittest.TestCase):
    def test_order_distinguishes_sequences(self):
        h = self.module()
        d = 8192
        abc = h.encode_sequence(["alpha", "beta", "gamma"], d)
        bga = h.encode_sequence(["beta", "gamma", "alpha"], d)
        gab = h.encode_sequence(["gamma", "alpha", "beta"], d)
        bac = h.encode_sequence(["beta", "alpha", "gamma"], d)
        cba = h.encode_sequence(["gamma", "beta", "alpha"], d)
        # identical input encodes identically
        self.assertEqual(abc, h.encode_sequence(["alpha", "beta", "gamma"], d))
        self.assertEqual(h.similarity(abc, abc, d), 1.0)
        # a permutation in which every item changes position is near-orthogonal
        for other in (bga, gab):
            self.assertLess(abs(h.similarity(abc, other, d)), 0.10,
                            "sequence encoding must distinguish item order")
        # a permutation where an item keeps its position is still clearly
        # distinguishable from an identical encoding (majority theory gives
        # ~1/3 shared mass for a 3-item swap; nowhere near the 1.0 self-match)
        for other in (bac, cba):
            sim = h.similarity(abc, other, d)
            self.assertLess(abs(sim), 0.60,
                            "reordered sequence must not encode identically")
            self.assertLess(sim, 0.60)

    def test_single_item_and_validation(self):
        h = self.module()
        d = 8192
        # position 0 is unpermuted, so a one-item sequence is its atom
        self.assertEqual(h.encode_sequence(["solo"], d), h.atomic("solo", d))
        with self.assertRaises(ValueError):
            h.encode_sequence([], d)
        with self.assertRaises(ValueError):
            h.encode_sequence(["x"], 255)
        with self.assertRaises(TypeError):
            h.encode_sequence("bare-string", d)
        # integer items are used as vectors directly
        a = h.atomic("seq-int-a", d)
        self.assertEqual(h.encode_sequence([a], d), a)


class FastCleanupTests(ModuleMixin, unittest.TestCase):
    def test_fwht_agrees_with_brute_force(self):
        h = self.module()
        d = 256
        fc = h.FastCleanup(d)
        rng = random.Random(1234)
        true = h.codeword(d, 17)
        # 20% bit flips
        noisy = true ^ sum(1 << p for p in rng.sample(range(d), d // 5))
        sims = fc.similarities(noisy)
        # brute force over the ENTIRE codebook must agree with the FWHT scores
        for i in range(d):
            self.assertAlmostEqual(sims[i], h.similarity(noisy, h.codeword(d, i), d),
                                    places=10,
                                    msg=f"FWHT score disagrees with brute force at index {i}")
        best = max(range(d), key=lambda i: sims[i])
        self.assertEqual(best, 17)
        self.assertEqual(fc.cleanup(noisy, 1), [17])

    def test_noisy_codeword_recovery_8192(self):
        h = self.module()
        d = 8192
        rng = random.Random(20260925)
        idx = 1234
        true = h.codeword(d, idx)
        # ~15% bit flips
        noisy = true ^ sum(1 << p for p in rng.sample(range(d), int(d * 0.15)))
        fc = h.FastCleanup(d)
        sims = fc.similarities(noisy)
        top = fc.cleanup(noisy, 3)
        self.assertEqual(top[0], idx)
        self.assertIn(idx, top)
        # FWHT vs brute-force similarity on a sampled index set
        sample = rng.sample(range(d), 24)
        if idx not in sample:
            sample.append(idx)
        for i in sample:
            self.assertAlmostEqual(sims[i], h.similarity(noisy, h.codeword(d, i), d),
                                    places=10,
                                    msg=f"FWHT score disagrees with brute force at index {i}")

    def test_bind_unbind_then_cleanup(self):
        h = self.module()
        d = 8192
        i, j = 5, 900
        ci, cj = h.codeword(d, i), h.codeword(d, j)
        bound = h.bind(ci, cj)
        recovered = h.bind(bound, ci)
        self.assertEqual(recovered, cj)
        fc = h.FastCleanup(d)
        self.assertEqual(fc.cleanup(recovered, 1), [j])
        # XOR of two Sylvester rows is the COMPLEMENT of row (i XOR j):
        # bit j of a row is 1 when popcount(index & j) is even, so the XOR of
        # rows i and k has 1s exactly where row (i XOR k) has 0s.
        comp = h.codeword(d, i ^ j) ^ ((1 << d) - 1)
        self.assertEqual(bound, comp)
        self.assertEqual(h.similarity(bound, h.codeword(d, i ^ j), d), -1.0)
        # the binding itself therefore cleans up to something OTHER than
        # i, j, or i ^ j (row i^j scores exactly -1.0 against it)
        top = fc.cleanup(bound, 4)
        for bad in (i, j, i ^ j):
            self.assertNotIn(bad, top)

    def test_unrelated_vector_low_similarity(self):
        h = self.module()
        d = 8192
        noisy = h.atomic("cleanup-unrelated-noise", d)
        fc = h.FastCleanup(d)
        top = fc.cleanup(noisy, 4)  # must not crash
        self.assertEqual(len(top), 4)
        self.assertEqual(len(set(top)), 4)
        sims = fc.similarities(noisy)
        self.assertLess(max(sims), 0.15, "unrelated vector must not match any codeword strongly")
        for idx in top:
            self.assertLess(abs(h.similarity(noisy, h.codeword(d, idx), d)), 0.15)

    def test_determinism_across_calls(self):
        h = self.module()
        d = 8192
        self.assertEqual(h.codeword(d, 7), h.codeword(d, 7))
        fc = h.FastCleanup(d)
        noisy = h.codeword(d, 42) ^ h.atomic("det-noise", d)
        self.assertEqual(fc.cleanup(noisy, 2), fc.cleanup(noisy, 2))
        self.assertEqual(fc.similarities(noisy), fc.similarities(noisy))
        self.assertEqual(h.permute(noisy, 3, d), h.permute(noisy, 3, d))
        self.assertEqual(h.encode_sequence(["a", "b"], d), h.encode_sequence(["a", "b"], d))

    def test_hadamard_rows_orthogonal(self):
        h = self.module()
        d = 256
        # row 0 is the all-ones vector
        self.assertEqual(h.codeword(d, 0), (1 << d) - 1)
        for i in range(6):
            self.assertEqual(h.similarity(h.codeword(d, i), h.codeword(d, i), d), 1.0)
            for j in range(i):
                self.assertEqual(h.similarity(h.codeword(d, i), h.codeword(d, j), d), 0.0)

    def test_validation(self):
        h = self.module()
        with self.assertRaises(ValueError):
            h.FastCleanup(8191)
        with self.assertRaises(ValueError):
            h.FastCleanup(1000)
        self.assertEqual(h.FastCleanup(2048).dimensions, 2048)
        with self.assertRaises(ValueError):
            h.codeword(256, 256)
        with self.assertRaises(ValueError):
            h.codeword(1000, 5)
        with self.assertRaises((ValueError, TypeError)):
            h.codeword(256, "7")
        fc = h.FastCleanup(256)
        with self.assertRaises(ValueError):
            fc.cleanup(0, 0)
        with self.assertRaises(ValueError):
            fc.cleanup(0, 257)
        with self.assertRaises(ValueError):
            fc.cleanup(1 << 256, 1)


if __name__ == "__main__":
    unittest.main()
