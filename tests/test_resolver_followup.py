"""Safe-text admission keeps its policy without Python per-character scans."""
import subprocess
import unittest
from unittest.mock import patch

from palimpsest.code_index import CodeIndex
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class SafeTextWorkTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_avoids_python_ordinal_scan_with_equal_edges(self):
        service = Service(self.store)
        path = self.root / "large.json"
        path.write_text('{"selected":"app.leaf","padding":"' + 'x' * 8192 + '"}')
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        def edges():
            with self.store.read_connection() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT f.path,e.source_symbol_id,e.target_name,e.kind,e.line,"
                    "e.resolved_symbol_id,e.resolution,e.precision FROM code_edges e "
                    "JOIN code_files f ON f.id=e.file_id ORDER BY f.path,e.id")]
        before = edges()
        self.assertTrue(any(row[0] == "large.json" and row[3] == "configuration" for row in before))
        calls = []
        def observed_ord(value):
            calls.append(1)
            return ord(value)
        with patch("palimpsest.code_index.ord", observed_ord, create=True):
            service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(edges(), before)
        self.assertLessEqual(len(calls), 16, "safe-text admission scans each character in Python")

    def test_safe_text_matches_original_policy_at_byte_and_character_boundaries(self):
        def original(data):
            if b"\0" in data[:8192]:
                return None
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                return None
            if sum(1 for c in text[:8192] if ord(c) < 9 or 13 < ord(c) < 32) > 4:
                return None
            return text
        cases = [b"", b"\xff", b"x" * 9000, "α😀\n\t".encode()]
        for code in range(128):
            for count in (1, 4, 5):
                cases.append(("α" * 4096 + chr(code) * count).encode())
                cases.append(("x" * 8191 + chr(code) * count).encode())
        cases.extend([
            b"x" * 8191 + b"\0", b"x" * 8192 + b"\0",
            ("α" * 4096 + "\0" * 4).encode(),
            ("α" * 4096 + "\0" * 5).encode(),
            ("x" * 8192 + "\x01" * 5).encode(),
        ])
        for data in cases:
            with self.subTest(length=len(data), prefix=data[:8]):
                self.assertEqual(CodeIndex._safe_text(None, data), original(data))
