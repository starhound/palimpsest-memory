"""Per-file module fallback must not be recomputed for each parsed edge."""
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class FileSourceBindingReuseTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_derives_file_source_once_not_per_edge(self):
        service = Service(self.store)
        counts = []
        base = (self.root / "app.py").read_text()
        for repetitions in (1, 80):
            (self.root / "app.py").write_text(base + "leaf()\n" * repetitions)
            subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
            stems = []

            class ObservedPath(type(Path())):
                @property
                def stem(self):
                    if str(self) == "app.py":
                        stems.append(str(self))
                    return super().stem

            with patch("palimpsest.code_index.Path", ObservedPath):
                service.dispatch("code_refresh", {"repository": str(self.root)})
            with self.store.read_connection() as db:
                rows = db.execute("SELECT e.source_symbol_id,s.id FROM code_edges e JOIN code_files f ON f.id=e.file_id JOIN code_symbols s ON s.file_id=f.id AND s.kind='module' WHERE f.path='app.py' AND e.kind IN ('call','unresolved')").fetchall()
                self.assertGreaterEqual(len(rows), repetitions)
                self.assertTrue(all(row[0] == row[1] for row in rows))
            counts.append(len(stems))
        self.assertGreater(counts[0], 0)
        self.assertEqual(counts[1], counts[0], "file module fallback recomputed per edge")
