import json, tempfile, unittest
from pathlib import Path
from palimpsest import installer

class InstallerTests(unittest.TestCase):
    def test_doctor(self):
        result = installer.doctor()
        self.assertTrue(result['ok'], result)
        self.assertIn('mcp_stdio', result['checks'])

    def test_claude_install_preserves_existing(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'claude.json'; path.write_text(json.dumps({'theme':'dark'}))
            out = installer._install_claude(path)
            data = json.loads(out.read_text())
            self.assertEqual(data['theme'], 'dark')
            self.assertIn('palimpsest', data['mcpServers'])
            self.assertTrue(path.with_name(path.name + '.palimpsest-backup').exists())

    def test_codex_install_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.toml'
            installer._install_codex(path); first = path.read_text()
            installer._install_codex(path); self.assertEqual(first, path.read_text())
            self.assertEqual(first.count('[mcp_servers.palimpsest]'), 1)

if __name__ == '__main__': unittest.main()
