"""Run the downloaded-file entry point out of tree, never against the user's install."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'docs/site/install.ps1'
SHELL = shutil.which('pwsh') or shutil.which('powershell')


class InstallerPolicyTests(unittest.TestCase):
    def test_pins_follow_get_sh(self):
        self.assertTrue(SCRIPT.is_file())
        text = SCRIPT.read_text()
        for line in (ROOT / 'get.sh').read_text().splitlines():
            if line.strip().startswith(('revision=', 'digest=')):
                self.assertIn(line.split('=')[1], text)
        self.assertNotRegex(text.lower(), r'executionpolicy|invoke-expression|unblock-file')


@unittest.skipUnless(SHELL, 'PowerShell not installed')
class WindowsInstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='cli test ')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.dest = self.home / 'Palimpsest' / 'cli'
        self.env = os.environ | dict(LOCALAPPDATA=tmp.name, USERPROFILE=tmp.name, HOME=tmp.name,
                                     PYTHON=sys.executable, INSTALL_SCRIPT=str(SCRIPT))

    def run_script(self, *args):
        assert SHELL
        return subprocess.run([SHELL, '-NoProfile', *args], env=self.env, cwd=self.home,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=600)

    def test_redirected_input_does_not_start_install(self):
        result = self.run_script('-File', str(SCRIPT))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Run in a terminal', result.stdout)
        self.assertFalse(self.dest.exists())

    def test_existing_install_is_untouched(self):
        self.dest.mkdir(parents=True)
        marker = self.dest / 'marker'
        marker.write_text('original')
        result = self.run_script('-File', str(SCRIPT), '-Doctor')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already exists', result.stdout)
        self.assertEqual(list(self.dest.iterdir()), [marker])
        self.assertEqual(marker.read_text(), 'original')

    def test_linked_parent_is_rejected(self):
        target = self.home / 'other'
        target.mkdir()
        try:
            self.dest.parent.symlink_to(target, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        result = self.run_script('-File', str(SCRIPT), '-Doctor')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('symlink or junction', result.stdout)
        self.assertEqual(list(target.iterdir()), [])

    def test_corrupt_download_rolls_back(self):
        result = self.run_script('-Command', '''
            function Invoke-WebRequest { param($OutFile) Set-Content -LiteralPath $OutFile -Value corrupt }
            & $env:INSTALL_SCRIPT -Doctor
        ''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('checksum mismatch', result.stdout)
        self.assertFalse(self.dest.exists())

    def test_failed_replacement_keeps_original(self):
        self.dest.mkdir(parents=True)
        marker = self.dest / 'marker'
        marker.write_text('original')
        result = self.run_script('-Command', '''
            function Invoke-WebRequest { param($OutFile) Set-Content -LiteralPath $OutFile -Value corrupt }
            & $env:INSTALL_SCRIPT -SideBySide -Doctor
        ''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('checksum mismatch', result.stdout)
        self.assertEqual(marker.read_text(), 'original')
        self.assertFalse(self.dest.with_name('cli-next').exists())

    @unittest.skipUnless(os.getenv('RUN_WINDOWS_INSTALL') == '1', 'requires GitHub and PyPI')
    def test_real_minimal_install(self):
        result = self.run_script('-File', str(SCRIPT), '-Doctor', '-Minimal')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('"action": "doctor"', result.stdout)
        self.assertEqual((self.dest / 'palimpsest-install-profile').read_text().strip(), 'minimal')
        python = self.dest / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        subprocess.run([python, '-I', '-c', 'import importlib.util, palimpsest; '
                        'assert not any(map(importlib.util.find_spec, ("mcp", "onnxruntime", "tree_sitter")))'],
                       cwd=self.home, check=True)

    @unittest.skipUnless(os.getenv('RUN_WINDOWS_INSTALL') == '1', 'requires GitHub and PyPI')
    def test_real_install(self):
        result = self.run_script('-File', str(SCRIPT), '-Doctor')
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn('"action": "doctor"', result.stdout)
        self.assertFalse(list(self.dest.glob('*.tar.gz')))
        self.assertEqual((self.dest / 'palimpsest-install-profile').read_text().strip(), 'full')
        python = self.dest / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        subprocess.run([python, '-I', '-c', 'import palimpsest, mcp, tree_sitter, cryptography'],
                       cwd=self.home, check=True)


if __name__ == '__main__':
    unittest.main()
