"""Detached signatures identify configured keys without granting import authority."""

import base64
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:
    Ed25519PrivateKey = None

from palimpsest.session_handoff import (
    _canonical,
    _digest,
    session_export,
    session_import,
)
from palimpsest.store import Store


@unittest.skipUnless(
    Ed25519PrivateKey is not None, "audit extra required for Ed25519 cases"
)
class HandoffSignatureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "db", namespace="n", workspace="w")
        self.store.session_put(
            "work", "Synthetic signed working item", source="fixture"
        )
        self.document = session_export(self.store, "work")["document"]
        self.private = Ed25519PrivateKey.generate()
        raw = self.private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.key_id = hashlib.sha256(raw).hexdigest()
        self.config = self.root / "trust.json"
        self.trust = {
            "format": "palimpsest-handoff-trust",
            "version": 1,
            "keys": {
                self.key_id: {
                    "algorithm": "Ed25519",
                    "public_key_b64": base64.b64encode(raw).decode(),
                    "revoked": False,
                }
            },
        }
        self.write_trust()
        self.environment = patch.dict(
            os.environ, {"PALIMPSEST_HANDOFF_TRUST_KEYS": str(self.config)}
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def write_trust(self):
        self.config.write_text(json.dumps(self.trust))
        self.config.chmod(0o600)

    def envelope(self, document=None):
        document = document or self.document
        payload = b"palimpsest-session-handoff-signature-v1\x00" + _canonical(document)
        return {
            "format": "palimpsest-session-signature",
            "version": 1,
            "canonical_payload": "session-handoff-canonical-v1",
            "algorithm": "Ed25519",
            "key_id": self.key_id,
            "signature_b64": base64.b64encode(self.private.sign(payload)).decode(),
        }

    def verify(self, envelope=None, document=None):
        from palimpsest.handoff_signatures import verify

        return verify(document or self.document, envelope)

    def test_configured_signature_and_unsigned_input_have_distinct_content_free_results(
        self,
    ):
        unsigned = self.verify()
        self.assertEqual(unsigned["signature_status"], "unsigned_untrusted")
        signed = self.verify(self.envelope())
        self.assertEqual(signed["signature_status"], "configured_key_signature_valid")
        self.assertFalse(signed["grants_scope_or_promotion_authority"])
        self.assertNotIn("Synthetic signed", json.dumps(signed))
        self.assertEqual(signed["document_sha256"], self.document["sha256"])

    def test_rehashed_modified_payload_unknown_key_and_algorithm_are_refused(self):
        envelope = self.envelope()
        changed = json.loads(json.dumps(self.document))
        changed["items"][0]["content"] = "Changed synthetic item"
        changed["sha256"] = _digest({k: v for k, v in changed.items() if k != "sha256"})
        with self.assertRaises(ValueError):
            self.verify(envelope, changed)
        for fields in (
            {"key_id": "0" * 64},
            {"algorithm": "none"},
            {"version": True},
            {"canonical_payload": "future-v2"},
            {"public_key_b64": "caller-key"},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.verify({**envelope, **fields})

    def test_revocation_is_reread_and_replay_never_bypasses_scope(self):
        envelope = self.envelope()
        self.assertEqual(self.verify(envelope), self.verify(envelope))
        foreign = Store(self.root / "db", namespace="n", workspace="foreign")
        with self.assertRaises(ValueError):
            session_import(foreign, self.document)
        self.assertEqual(
            [row for row in self.store.list_facts() if row["memory_type"] != "working"],
            [],
        )
        self.trust["keys"][self.key_id]["revoked"] = True
        self.write_trust()
        with self.assertRaises(ValueError):
            self.verify(envelope)

    def test_unconfigured_insecure_symlink_and_modified_key_files_are_refused(self):
        envelope = self.envelope()
        self.assertEqual(
            self.verify(envelope)["signature_status"], "configured_key_signature_valid"
        )
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            self.verify(envelope)
        self.config.chmod(0o666)
        with self.assertRaises(ValueError):
            self.verify(envelope)

        self.config.chmod(0o600)
        linked = self.root / "linked.json"
        linked.symlink_to(self.config)
        with (
            patch.dict(os.environ, {"PALIMPSEST_HANDOFF_TRUST_KEYS": str(linked)}),
            self.assertRaises(ValueError),
        ):
            self.verify(envelope)
        self.trust["keys"][self.key_id]["public_key_b64"] = base64.b64encode(
            b"x" * 32
        ).decode()
        self.write_trust()
        with self.assertRaises(ValueError):
            self.verify(envelope)

    def test_actual_cli_verifies_without_opening_a_database_or_echoing_content(self):
        import subprocess
        import sys

        document = self.root / "handoff.json"
        envelope = self.root / "signature.json"
        document.write_text(json.dumps(self.document))
        envelope.write_text(json.dumps(self.envelope()))
        absent = self.root / "absent" / "db"
        command = [
            sys.executable,
            "-m",
            "palimpsest.cli",
            "--db",
            str(absent),
            "session-signature-verify",
            str(document),
            "--signature",
            str(envelope),
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout)["signature_status"],
            "configured_key_signature_valid",
        )
        self.assertNotIn("Synthetic signed", result.stdout)
        self.assertFalse(absent.parent.exists())
        self.config.chmod(0o666)
        refused = subprocess.run(command, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(refused.returncode, 0)
        self.assertNotIn("Synthetic signed", refused.stderr)
        self.assertFalse(absent.parent.exists())

    def test_actual_mcp_verifies_but_refuses_caller_supplied_trust_keys(self):
        import asyncio

        try:
            from adapters import palimpsest_mcp as adapter
            from mcp.server.fastmcp.exceptions import ToolError
        except ImportError:
            self.skipTest("MCP extra required")
        from palimpsest.service import Service

        service = Service(self.store)
        server = adapter.StrictFastMCP("handoff-signature-fixture")
        server.add_tool(adapter.session_signature_verify)

        async def exercise():
            with patch.object(adapter, "get_service", return_value=service):
                arguments = {"document": self.document, "signature": self.envelope()}
                result = await server.call_tool("session_signature_verify", arguments)
                self.assertIn("configured_key_signature_valid", str(result))
                self.assertNotIn("Synthetic signed", str(result))
                with self.assertRaises(ToolError):
                    await server.call_tool(
                        "session_signature_verify",
                        {**arguments, "trusted_keys": self.trust},
                    )

        asyncio.run(exercise())
