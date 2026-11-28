"""Literal-prefix derivation belongs to one admitted resolver snapshot."""
import cProfile
import pstats
import subprocess
import unittest

from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class ConfigurationLiteralProfilesTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_profiles_each_literal_once_across_files(self):
        service = Service(self.store)

        def refresh():
            profile = cProfile.Profile()
            profile.runcall(service.dispatch, "code_refresh", {"repository": str(self.root)})
            calls = 0
            for key, entry in pstats.Stats(profile).stats.items():
                if key[2] == "<method 'find' of 'str' objects>":
                    calls += sum(value[0] for caller, value in entry[4].items()
                                 if caller[2] == "contains")
            return calls

        one = refresh()
        for i in range(12):
            # Different contents must not reuse another file's containment.
            text = '{"target": ".leaf"}' if i % 2 == 0 else '{"target": ".absent"}'
            (self.root / f"extra{i}.json").write_text(text)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        many = refresh()
        with self.store.read_connection() as db:
            rows = db.execute("SELECT f.path,s.qualified_name FROM code_edges e JOIN code_files f ON f.id=e.file_id JOIN code_symbols s ON s.id=e.resolved_symbol_id WHERE e.kind='configuration' AND f.path LIKE 'extra%' ORDER BY f.path,s.qualified_name").fetchall()
        self.assertEqual([tuple(row) for row in rows], sorted(
            (f"extra{i}.json", name) for i in range(0, 12, 2)
            for name in ("First.leaf", "Second.leaf")))
        self.assertGreater(one, 0)
        self.assertEqual(many, one, "literal dot profiles recomputed for every configuration file")
