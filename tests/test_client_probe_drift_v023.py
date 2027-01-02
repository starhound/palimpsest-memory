"""Edits while a candidate runtime is being probed must survive setup."""

from unittest.mock import patch

from integrations.claude_code import config
from palimpsest import client_setup_common as common
from tests.test_setup_cli import SetupCase, runtime


class ClientProbeDrift(SetupCase):
    def test_install_respects_concurrent_config_creation(self):
        self.use_runtime(runtime(self.root / "candidate"))

        def change(*args):
            self.config.write_text('{"theme":"light"}')
            return {"ok": True}

        with patch.object(common, "probe_runtime", side_effect=change) as probe:
            with self.assertRaisesRegex(ValueError, "changed during verification"):
                config.install(self.config, db=self.db, state=self.state, probe=True)
            probe.assert_called_once()
        self.assertEqual(self.config.read_text(), '{"theme":"light"}')
        self.assertFalse(common._receipt(self.config).exists())
        self.assertFalse(self.state.exists())

    def test_repair_checks_config_and_receipt_before_switch(self):
        self.use_runtime(runtime(self.root / "initial"))
        config.install(self.config, db=self.db, state=self.state)
        original = self.state.read_bytes()
        receipt = common._receipt(self.config)
        self.use_runtime(runtime(self.root / "candidate"))
        for path in (self.config, receipt):
            with self.subTest(name=path.name):

                def change(*args, path=path):
                    path.write_bytes(path.read_bytes() + b" ")
                    return {"ok": True}

                before = path.read_bytes()
                with patch.object(common, "probe_runtime", side_effect=change) as probe:
                    with self.assertRaisesRegex(
                        ValueError, "changed during verification"
                    ):
                        config.repair(self.config, state=self.state)
                    probe.assert_called_once()
                self.assertEqual(path.read_bytes(), before + b" ")
                self.assertEqual(self.state.read_bytes(), original)
                self.assertFalse(
                    self.state.with_name(self.state.name + ".previous").exists()
                )
        with patch.object(common, "probe_runtime", return_value={"ok": True}):
            config.repair(self.config, state=self.state)
        self.assertNotEqual(self.state.read_bytes(), original)
