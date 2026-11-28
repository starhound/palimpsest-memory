"""Repeated target parsing is local to one admitted resolver snapshot."""
import subprocess
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class ResolverTargetReuseTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_parses_repeated_path_target_once(self):
        (self.root / "target.ts").write_text("export function unique() { return 1; }\n")
        for i in range(8):
            (self.root / f"caller{i}.ts").write_text("import './target';\n")
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})

        def snapshot():
            with self.store.read_connection() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,"
                    "resolution,precision FROM code_edges ORDER BY file_id,line,target_name,kind"
                )]

        before = snapshot()
        self.assertEqual(sum(row[1] == "./target" for row in before), 8)
        counts = Counter()
        real_resolve = service.code_index._resolve_edges

        def observed(db, rid, budget=None):
            def counted(value):
                counts[str(value)] += 1
                return Path(value)
            with patch("palimpsest.code_index.Path", side_effect=counted):
                return real_resolve(db, rid, budget)

        with patch.object(service.code_index, "_resolve_edges", side_effect=observed):
            service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(snapshot(), before)
        self.assertEqual(counts["./target"], 1, "same target reparsed per edge")
