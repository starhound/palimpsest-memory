import contextlib
import json
import os
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from palimpsest.pal_cog import diagnose, main, profile_home


class PalCogTests(unittest.TestCase):
    def test_profile_selection_precedes_any_credential_access(self):
        with tempfile.TemporaryDirectory() as root:
            profile = Path(root) / "profile"
            profile.mkdir()
            self.assertEqual(profile_home(str(profile)), profile.resolve())
            with self.assertRaisesRegex(ValueError, "absolute"):
                profile_home("relative-profile")

    def test_diagnostics_are_profile_scoped_and_do_not_claim_download(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "isolated-profile"
            home.mkdir()
            (home / "plugins" / "palimpsest").mkdir(parents=True)
            report = diagnose(home)
            self.assertEqual(report["profile"], str(home.resolve()))
            self.assertTrue(report["plugin_present"])
            self.assertFalse(report["weights_downloaded"])

    def test_disabled_environment_reports_disabled_without_probe(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "profile"
            home.mkdir()
            with patch.dict(os.environ, {"PALIMPSEST_COGNITION": "0"}):
                report = diagnose(home)
            self.assertFalse(report["cognition_enabled"])
            self.assertFalse(report["encoder_ready"])
            self.assertFalse(report["weights_downloaded"])

    def test_missing_config_and_invalid_profile_binding_are_never_ready(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "profile"
            home.mkdir()
            report = diagnose(home)
            self.assertFalse(report["config_present"])
            self.assertFalse(report["ok"])
            (home / "config.yaml").write_text("memory: {}\n", encoding="utf-8")
            report = diagnose(home)
            self.assertFalse(report["ok"])
            # Even if host packages/model are installed, an unbound profile is
            # not ready; unit fixtures intentionally have no bound plugin.
            self.assertFalse(report["plugin_present"])

    def test_verified_model_does_not_substitute_for_a_bound_authority(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {'PALIMPSEST_COGNITION': '1'}), \
             patch('palimpsest.domains.cognition.cog_token.runtime_state', return_value={'state': 'ready'}), \
             patch('palimpsest.domains.cognition.cog_token.model_state', return_value={'state': 'verified'}):
            home = Path(temp).resolve()
            (home / 'config.yaml').write_text('memory: {provider: palimpsest}\n')
            plugin = home / 'plugins/palimpsest'
            plugin.mkdir(parents=True)
            self.assertFalse(diagnose(home)['ok'])
            config = dict(endpoint='http://127.0.0.1:54400/mcp', namespace='n', workspace='w',
                          hermes_home=str(home), read_token_file=str(home / 'reader'))
            (home / 'reader').write_text('r' * 32)
            (home / 'reader').chmod(0o600)
            (plugin / 'authority.json').write_text(json.dumps(config))
            (plugin / 'authority.json').chmod(0o600)
            self.assertTrue(diagnose(home)['ok'])
            config['hermes_home'] = str(home / 'other')
            (plugin / 'authority.json').write_text(json.dumps(config))
            self.assertFalse(diagnose(home)['ok'])

    def test_real_cli_invocation_emits_json(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "profile"
            home.mkdir()
            (home / "plugins").mkdir()
            out = StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["doctor", "--hermes-home", str(home)])
            report = json.loads(out.getvalue())
            self.assertEqual(code, 1)
            self.assertEqual(report["profile"], str(home.resolve()))
            self.assertFalse(report["weights_downloaded"])


if __name__ == "__main__":
    unittest.main()
