"""Public CLI defaults must not point into the maintainer's home."""
import argparse
from pathlib import Path
import unittest
from unittest.mock import patch
from palimpsest.cli import build_parser


class PortablePublicDefaultsTests(unittest.TestCase):
    def test_local_cli_uses_invoking_home_and_explicit_path_wins(self):
        home = Path('/synthetic/operator-home')
        with patch('pathlib.Path.home', return_value=home):
            parser = build_parser()
        self.assertEqual(parser.parse_args(['health']).db,
                         str(home / '.local/share/palimpsest/memory.sqlite3'))
        self.assertEqual(parser.parse_args(['--db', '/synthetic/explicit.db', 'health']).db,
                         '/synthetic/explicit.db')

    def test_mcp_entrypoints_resolve_home_before_any_store_or_network(self):
        from adapters import palimpsest_mcp, palimpsest_mcp_http
        class StopBeforeIO(Exception):
            pass
        for module in (palimpsest_mcp, palimpsest_mcp_http):
            with self.subTest(module=module.__name__):
                seen = []
                def parse(parser, *args, **kwargs):
                    seen.append(parser.get_default('db'))
                    raise StopBeforeIO()
                with patch('pathlib.Path.home', return_value=Path('/synthetic/operator-home')),                      patch.object(argparse.ArgumentParser, 'parse_args', parse),                      patch.object(module, 'Store', side_effect=AssertionError('unexpected Store')):
                    with self.assertRaises(StopBeforeIO):
                        module.main()
                self.assertEqual(seen, ['/synthetic/operator-home/.local/share/palimpsest/memory.sqlite3'])

    def test_public_templates_and_state_exclusions(self):
        import subprocess
        root = Path(__file__).resolve().parents[1]
        for name in ('deploy/palimpsest.service', 'deploy/palimpsest-global.service', '.env.example'):
            with self.subTest(template=name):
                path = root / name
                if not path.is_file():
                    # The deploy unit templates are private deployment inputs,
                    # deliberately kept outside the public source-only snapshot
                    # (see docs/public-release-checklist.md). The maintainer-home
                    # leak check is only meaningful when a template is present.
                    self.skipTest(
                        "template %s not shipped in this source-only snapshot" % name)
                text = path.read_text()
                self.assertNotIn('/home/example', text)
                self.assertNotIn('User=example', text)
        self.assertTrue((root / 'LICENSE').read_text().startswith('MIT License'))
        for name in ('SECURITY.md', 'CONTRIBUTING.md', 'docs/public-release-checklist.md'):
            self.assertTrue((root / name).is_file())
        private = ['.env.production', 'test.db', 'operator.sqlite', 'operator.pem', 'operator.key']
        result = subprocess.run(['git', 'check-ignore', '--no-index', *private],
                                cwd=root, capture_output=True, text=True)
        self.assertEqual(set(result.stdout.splitlines()), set(private))
        self.assertEqual(subprocess.run(['git', 'check-ignore', '--no-index', '.env.example'],
                                       cwd=root, capture_output=True).returncode, 1)
