"""Configuration edges only derive from bytes bound to the indexed hash."""
import hashlib
import os
import subprocess
import unittest
from unittest.mock import patch

from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class ConfigurationSourceHashTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_index_suppresses_changed_configuration_and_refresh_recovers(self):
        service = Service(self.store)
        self.index = service.code_index
        path = self.root / "config.json"
        original = b'{"target": "app.leaf"}'
        changed = b'{"target": "app.none"}'
        self.assertEqual(len(original), len(changed))
        path.write_bytes(original)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service.dispatch("code_index_repository", {"path": str(self.root)})

        def config_edges():
            with self.store.read_connection() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT e.target_name,e.resolution,e.precision FROM code_edges e "
                    "JOIN code_files f ON f.id=e.file_id "
                    "WHERE f.path='config.json' AND e.kind='configuration' ORDER BY e.id"
                )]

        before = config_edges()
        self.assertTrue(before)
        self.assertTrue(all(row == ("leaf", "resolved", 1.0) for row in before))
        resolve = self.index._resolve_edges
        admitted = []

        def mutate_after_capture(db, rid, budget=None):
            row = db.execute("SELECT hash FROM code_files WHERE repository_id=? "
                             "AND path='config.json'", (rid,)).fetchone()
            admitted.append(row["hash"])
            # Keep both length and mtime: only a content hash detects this edit.
            stat = path.stat()
            path.write_bytes(changed)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            try:
                return resolve(db, rid, budget)
            finally:
                # A transient edit can disappear before the final snapshot check.
                path.write_bytes(original)
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        # The captured bytes now omit the known target; the late reread adds it.
        original, changed = changed, original
        path.write_bytes(original)
        with patch.object(self.index, "_resolve_edges", side_effect=mutate_after_capture):
            result = service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertGreater(result["files_indexed"], 0)
        self.assertEqual(admitted, [hashlib.sha256(original).hexdigest()])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(config_edges(), [],
                         "configuration edges used bytes not bound to the indexed hash")
        # A subsequent explicit index captures the new bytes and can derive edges.
        path.write_bytes(changed)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(config_edges(), before)
