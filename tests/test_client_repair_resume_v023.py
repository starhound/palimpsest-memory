"""Interrupt a managed argv migration on either side of the config replacement."""

import json
from unittest.mock import patch

from integrations.claude_code import config
from palimpsest import client_setup_common as common
from tests import test_setup_cli as setup


class ResumeMigration(setup.SetupCase):
    def interrupt(self, after):
        old = setup.RepairTests.legacy_install(self)
        self.use_runtime(setup.runtime(self.root / "candidate"))
        original = common.atomic
        self.receipt = common._receipt(self.config)

        def stop(path, text):
            if path == self.config:
                if after:
                    original(path, text)
                raise InterruptedError("config replacement")
            original(path, text)

        with patch.object(common, "atomic", side_effect=stop):
            with self.assertRaises(InterruptedError):
                config.repair(self.config, state=self.state, probe=False)
        return old

    def resume(self, after):
        old = self.interrupt(after)
        original = self.state.read_bytes()
        data = json.loads(self.config.read_text())
        data["theme"] = "light"
        self.config.write_text(json.dumps(data))
        config.repair(self.config, state=self.state, probe=False)
        data = json.loads(self.config.read_text())
        entry = data["mcpServers"]["palimpsest"]
        self.assertEqual(entry["args"], old["args"][1:])
        self.assertEqual(entry["command"], str(self.state))
        self.assertEqual(data["theme"], "light")
        record = json.loads(self.receipt.read_text())
        self.assertNotIn("pending", record)
        self.assertEqual(record["owned"], entry)
        before = self.config.read_bytes(), self.receipt.read_bytes()
        config.repair(self.config, state=self.state, probe=False)
        self.assertEqual(before, (self.config.read_bytes(), self.receipt.read_bytes()))
        self.assertEqual(self.state.read_bytes(), original)
        config.uninstall(self.config)
        self.assertEqual(
            json.loads(self.config.read_text()), {"theme": "light", "mcpServers": {}}
        )

    def test_before_replace(self):
        self.resume(False)

    def test_after_replace(self):
        self.resume(True)

    def test_changed_scope_is_not_recovered_as_owned(self):
        self.interrupt(False)
        data = json.loads(self.config.read_text())
        data["mcpServers"]["palimpsest"]["args"][-1] = "other"
        self.config.write_text(json.dumps(data))
        before = self.config.read_bytes(), self.receipt.read_bytes()
        with self.assertRaisesRegex(ValueError, "changed"):
            config.repair(self.config, state=self.state, probe=False)
        self.assertEqual(before, (self.config.read_bytes(), self.receipt.read_bytes()))

    def test_receipt_edit_during_config_replace_is_not_overwritten(self):
        setup.RepairTests.legacy_install(self)
        self.use_runtime(setup.runtime(self.root / "candidate"))
        receipt = common._receipt(self.config)
        original = common.atomic

        def concurrent_edit(path, text):
            original(path, text)
            if path == self.config:
                receipt.write_text('{"client":"other"}')

        with patch.object(common, "atomic", side_effect=concurrent_edit):
            with self.assertRaisesRegex(ValueError, "changed"):
                config.repair(self.config, state=self.state, probe=False)
        self.assertEqual(receipt.read_text(), '{"client":"other"}')

    def test_install_cannot_recreate_a_removed_pending_entry(self):
        self.interrupt(False)
        self.config.write_text('{"theme":"light"}')
        before = self.receipt.read_bytes()
        with self.assertRaisesRegex(ValueError, "pending"):
            config.install(self.config, db=self.db, state=self.state)
        self.assertEqual(self.receipt.read_bytes(), before)
        self.assertEqual(self.config.read_text(), '{"theme":"light"}')

    def test_resume_cannot_switch_to_another_launcher(self):
        self.interrupt(False)
        other = self.root / "other-launcher"
        with self.assertRaises(ValueError):
            config.repair(self.config, state=other, probe=False)
        self.assertFalse(other.exists())
