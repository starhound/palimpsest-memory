"""Compatibility checks for the canonical domain package layout."""
from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path


class DomainPackageLayoutTests(unittest.TestCase):
    def test_opensearch_public_imports_keep_one_module_identity(self):
        canonical = importlib.import_module("palimpsest.domains.opensearch.search_envelope")
        legacy = importlib.import_module("palimpsest.opensearch_search_envelope")
        self.assertIs(legacy, canonical)
        self.assertIs(sys.modules[legacy.__name__], legacy)
        self.assertEqual(Path(legacy.__file__).resolve().parent.name, "opensearch")

    def test_legacy_dotted_import_first_keeps_one_module_identity(self):
        import subprocess
        import textwrap

        code = textwrap.dedent("""
            import importlib, sys
            import palimpsest.opensearch_authority as old
            from palimpsest.domains.opensearch import authority as new
            from palimpsest.opensearch_authority import OpenSearchAuthority
            assert old is new
            assert OpenSearchAuthority is new.OpenSearchAuthority
            assert sys.modules['palimpsest.opensearch_authority'] is new
            assert new.__file__.endswith('/domains/opensearch/authority.py')
        """)
        subprocess.run([sys.executable, "-c", code], check=True)

    def test_vector_invalidation_legacy_and_domain_imports_share_identity(self):
        old = importlib.import_module("palimpsest.vector_invalidation")
        new = importlib.import_module("palimpsest.domains.vectors.vector_invalidation")
        self.assertIs(old, new)
        self.assertEqual(Path(new.__file__).resolve().parts[-3:], ("domains", "vectors", "vector_invalidation.py"))

    def test_all_legacy_domain_module_names_resolve_to_one_canonical_module(self):
        from palimpsest import _DOMAIN_MODULES

        package_root = Path(__file__).resolve().parents[1] / "palimpsest"
        for legacy_name, relative_name in _DOMAIN_MODULES.items():
            with self.subTest(module=legacy_name):
                canonical = importlib.import_module(f"palimpsest.{relative_name}")
                legacy = importlib.import_module(f"palimpsest.{legacy_name}")
                self.assertIs(legacy, canonical)
                self.assertIsInstance(canonical.__file__, str)
                if legacy_name not in {"hermes_patch", "hermes_setup", "openclaw_setup"}:
                    expected = package_root.joinpath(*relative_name.split(".")).with_suffix(".py")
                    self.assertEqual(Path(str(canonical.__file__)).resolve(), expected.resolve())

    def test_host_setup_modules_keep_their_integration_implementations(self):
        for name, path in (
            ("hermes_patch", "integrations.hermes.patch"),
            ("hermes_setup", "integrations.hermes.setup"),
            ("openclaw_setup", "integrations.openclaw.setup"),
        ):
            with self.subTest(module=name):
                legacy = importlib.import_module(f"palimpsest.{name}")
                integration = importlib.import_module(path)
                self.assertIs(legacy, integration)
                self.assertEqual(Path(legacy.__file__).resolve(),
                                 Path(__file__).resolve().parents[1] / Path(*path.split(".")).with_suffix(".py"))

    def test_legacy_attribute_import_keeps_one_module_identity(self):
        canonical = importlib.import_module("palimpsest.domains.opensearch.authority")
        from palimpsest import opensearch_authority
        self.assertIs(opensearch_authority, canonical)
        self.assertIs(sys.modules["palimpsest.opensearch_authority"], canonical)


if __name__ == "__main__":
    unittest.main()
