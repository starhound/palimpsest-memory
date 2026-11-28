"""Transaction-local Python module path reuse retains complete edge evidence."""
import subprocess
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from tests import test_code_resolution_work as fixtures


class PythonPathReuseTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_repeat_derives_each_candidate_file_path_once(self):
        (self.root / "pkg").mkdir()
        (self.root / "pkg/__init__.py").write_text("def exported():\n    return 1\n")
        (self.root / "pkg/module.py").write_text("def separate():\n    return 2\n")
        (self.root / "caller.py").write_text(
            "from pkg import exported\nfrom pkg.module import separate\n" +
            "exported()\nseparate()\n" * 30
        )
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        self.index.index_repository(str(self.root))

        def snapshot():
            with self.store.read_connection() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,"
                    "resolution,precision FROM code_edges ORDER BY file_id,line,target_name,kind"
                )]

        before = snapshot()
        self.assertTrue(any(row[1] == "pkg.exported" and row[6] == "resolved" for row in before))
        self.assertTrue(any(row[1] == "pkg.module.separate" and row[6] == "resolved" for row in before))
        paths = Counter()
        real_resolve = self.index._resolve_edges

        def observed(db, rid, budget=None):
            def counted(value):
                paths[str(value)] += 1
                return Path(value)
            with patch("palimpsest.code_index.Path", side_effect=counted):
                return real_resolve(db, rid, budget)

        with patch.object(self.index, "_resolve_edges", side_effect=observed):
            result = self.index.index_repository(str(self.root))
        self.assertEqual(result["files_indexed"], 0)
        self.assertEqual(snapshot(), before)
        for candidate in ("pkg/__init__.py", "pkg/module.py"):
            # One module-path derivation plus the existing config-suffix check.
            self.assertEqual(paths[candidate], 2, (candidate, dict(paths)))
