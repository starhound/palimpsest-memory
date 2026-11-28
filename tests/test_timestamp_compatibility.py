"""Timestamp spellings supported identically across Python 3.10–3.14."""
import unittest
from palimpsest.freshness import FreshnessPolicy

class TimestampCompatibilityTests(unittest.TestCase):
    def test_compact_offsets_match_colon_offsets(self):
        for compact, colon in [('2026-01-02T02:00:00+0200','2026-01-02T02:00:00+02:00'), ('2026-01-02T02:00:00.123456-0530','2026-01-02T02:00:00.123456-05:30')]:
            with self.subTest(compact=compact):
                parsed = FreshnessPolicy._timestamp(compact)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed, FreshnessPolicy._timestamp(colon))

    def test_malformed_offsets_remain_invalid(self):
        for value in ['2026-01-02T02:00:00+2460', '2026-01-02T02:00:00+02:xx', '2026-01-02T02:00:00+02000', '2026-01-02T02:00:00+0200junk']:
            with self.subTest(value=value):
                self.assertIsNone(FreshnessPolicy._timestamp(value))
