"""Configuration discovery refuses arbitrary bindings for ambiguous names."""
import subprocess
import unittest

from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class ConfigurationAmbiguityTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_abstains_on_duplicate_definitions_then_recovers(self):
        service = Service(self.store)
        (self.root / "first.py").write_text("def shared():\n    return 1\n")
        (self.root / "second.py").write_text("def shared():\n    return 2\n")
        (self.root / "unique.py").write_text("def solitary():\n    return 3\n")
        (self.root / "config.json").write_text('{"targets": [".shared", ".solitary"]}')
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)

        def bindings():
            with self.store.read_connection() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT e.target_name,f.path,e.resolution FROM code_edges e "
                    "JOIN code_symbols s ON s.id=e.resolved_symbol_id "
                    "JOIN code_files f ON f.id=s.file_id "
                    "WHERE e.kind='configuration' AND e.target_name IN ('shared','solitary') "
                    "ORDER BY e.target_name,f.path"
                )]

        service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(bindings(), [("solitary", "unique.py", "resolved")],
                         "ambiguous configuration name selected an arbitrary definition")
        # Renaming the competing definition through the real lifecycle allows a later refresh.
        (self.root / "second.py").write_text("def different():\n    return 2\n")
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(bindings(), [
            ("shared", "first.py", "resolved"),
            ("solitary", "unique.py", "resolved"),
        ])
